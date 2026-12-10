import hashlib
import time
from datetime import datetime, timedelta, timezone
from ipaddress import ip_address, ip_network
from typing import Annotated, Any

import jwt
from cachetools import TTLCache
from cachetools.func import ttl_cache
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer
from passlib.context import CryptContext
from pydantic import BaseModel
from sqlalchemy.orm import Session

from joeseln_backend.conf.base_conf import (
    ALLOWED_STATIC_TOKEN_NETS,
    INSTRUMENT_AS_ADMIN,
    JWT_ACCESS_TOKEN_EXPIRE_MINUTES,
    JWT_ACCESS_TOKEN_EXPIRE_SECONDS,  # noqa: F401
    JWT_ALGORITHM,
    JWT_DOWNLOAD_TOKEN_EXPIRE_MINUTES,
    JWT_LEEWAY,
    JWT_SECRET_KEY,
    STATIC_ADMIN_TOKEN,
)
from joeseln_backend.database.database import SessionLocal
from joeseln_backend.models.models import User as DBUser
from joeseln_backend.models.models import UserToken
from joeseln_backend.mylogging.root_logger import logger
from joeseln_backend.services.user.user_service import get_user_by_uname
from joeseln_backend.services.user_to_group.user_to_group_service import (
    get_user_with_groups_by_uname,
)


class Token(BaseModel):
    access_token: str
    token_type: str | None = None


class TokenWithDelta(BaseModel):
    access_token: str
    token_type: str | None = None
    token_validity: int


class TokenData(BaseModel):
    username: str | None = None


class User(BaseModel):
    username: str
    email: str | None = None
    full_name: str | None = None
    disabled: bool | None = None
    # we align to keycloak's realm access
    realm_access: Any | None = None


class UserInDB(User):
    hashed_password: str


pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/token")


def verify_password(plain_password, hashed_password):
    return pwd_context.verify(plain_password, hashed_password)


def get_password_hash(password):
    return pwd_context.hash(password)


def get_user(db, username: str):
    if username in db:
        user_dict = db[username]
        return UserInDB(**user_dict)


def get_user_without_pw_hash(db, username: str):
    if username in db:
        user_dict = db[username]
        return User(**user_dict)


def _authenticate_user(fake_db, username: str, password: str):
    user = get_user(fake_db, username)
    if not user:
        return False
    if not verify_password(password, user.hashed_password):
        return False
    return user


def authenticate_user(db: Session, username: str, password: str):
    user = get_user_by_uname(db, username)
    if not user:
        return False
    if user.deleted:
        return False
    if not verify_password(password, user.password):
        return False
    return user

# token used to donwload picture and file
token_cache = TTLCache(maxsize=1048576, ttl=JWT_DOWNLOAD_TOKEN_EXPIRE_MINUTES * 60)

def invalidate_download_token(resource_uuid):
    keys_to_delete = [key for key in token_cache if key.endswith(f":{resource_uuid}")]
    # Remove the tokens associated with the resource_id
    for key in keys_to_delete:
        del token_cache[key]


def build_download_token(user, resource_uuid) -> str:
    current_time = time.time()
    cache_key = f"{user.username}:{resource_uuid}"
    access_token = ""

    # Check if a valid token exists in the cache
    if cache_key in token_cache:
        token, expires_at = token_cache[cache_key]
        if current_time < expires_at:
            access_token = token
        else:
            del token_cache[cache_key]

    # Generate a new token if none exists or the existing one is expired
    if not access_token:
        access_token_expires = timedelta(
            minutes=JWT_DOWNLOAD_TOKEN_EXPIRE_MINUTES)
        access_token = create_access_token(
            data={"sub": user.username, "res": str(resource_uuid)},
            expires_delta=access_token_expires,
        )
        expires_at = current_time + access_token_expires.total_seconds()
        token_cache[cache_key] = (access_token, expires_at)

    return access_token


def create_access_token(data: dict, expires_delta: timedelta | None = None):
    to_encode = data.copy()
    issued_at = datetime.now(timezone.utc)
    if expires_delta:
        expire = issued_at + expires_delta
    else:
        expire = issued_at + timedelta(minutes=JWT_ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({"exp": expire, "iat": issued_at.timestamp()})
    encoded_jwt = jwt.encode(to_encode, JWT_SECRET_KEY, algorithm=JWT_ALGORITHM)
    return encoded_jwt


def get_user_from_jwt(
    db: Session,
    token: Annotated[str, Depends(oauth2_scheme)],
    resource_uuid=None,
):
    try:
        payload = jwt.decode(token, JWT_SECRET_KEY, algorithms=[JWT_ALGORITHM])
        # we aligned to keycloak's sub
        username: str = payload.get("sub")
        if username is None:
            return
        # download tokens are bound to a single resource
        if resource_uuid is not None and payload.get("res") != str(
                resource_uuid):
            return
        user = get_user_with_groups_by_uname(db=db, username=username)
        if user is None:
            return
        return user
    except jwt.exceptions.ExpiredSignatureError:
        # logger.info('token expired ')
        return

    except jwt.exceptions.PyJWTError as e:
        logger.error(f'PyJWTError: {e}')
        return


def is_allowed_ip(client_ip: str) -> bool:
    # wildcard => no restriction
    if "*" in ALLOWED_STATIC_TOKEN_NETS:
        return True
    try:
        ip = ip_address(client_ip)
    except ValueError:
        return False

    return any(
        ip in ip_network(net)
        for net in ALLOWED_STATIC_TOKEN_NETS
    )




@ttl_cache(maxsize=1024, ttl=120)
def _get_cached_user_with_groups(username: str):
    with SessionLocal() as db:
        user = get_user_with_groups_by_uname(db=db, username=username)
        if user is not None:
            db.expunge(user)
        return user


# routes user token can access.
USER_TOKEN_ROUTES = {
    "GET": {
        "read_labbooks",
        "read_labbook",
        "get_labbook_by_title",
        "search_in_labbook",
        "read_labbook_elems",
        "read_labbook_elems_table",
        "read_notes",
        "get_note",
        "read_pictures",
        "get_picture",
        "read_files",
        "get_file",
        "eln_search",
    },
    "POST": {
        "create_labbook_elem",
        "create_labbook_elem_bottom",
        "create_labbook_elem_at_row",
        "create_note",
        "upload_image",
        "upload_file",
        "create_comment",
    },
}


def get_current_user(
        request: Request,
        token: Annotated[str, Depends(oauth2_scheme)]):
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if token.startswith("eln_"):
        with SessionLocal() as db:
            owner = (
                db.query(DBUser)
                .join(UserToken, UserToken.user_id == DBUser.id)
                .filter(
                    UserToken.token_hash == hashlib.sha256(token.encode()).hexdigest(),
                    UserToken.expires_at
                    > datetime.now(timezone.utc).replace(tzinfo=None),
                    DBUser.deleted == False,
                )
                .first()
            )
            if owner is None:
                raise credentials_exception
            route = request.scope.get("route")
            if getattr(route, "name", None) not in USER_TOKEN_ROUTES.get(
                request.method, set()
            ):
                raise HTTPException(
                    status_code=403, detail="Denied for user token access scope"
                )
            user = get_user_with_groups_by_uname(db=db, username=owner.username)
            db.expunge(user)
            return user
    try:
        if token == STATIC_ADMIN_TOKEN:
            client_ip = request.client.host
            if not is_allowed_ip(client_ip=client_ip):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"STATIC_ADMIN_TOKEN not allowed from {client_ip}"
                )
            user = get_user_with_groups_by_uname(db=SessionLocal(),
                                                 username=INSTRUMENT_AS_ADMIN)
            return user
        else:
            payload = jwt.decode(token, JWT_SECRET_KEY, algorithms=[JWT_ALGORITHM])
            if "res" in payload:
                raise credentials_exception
            # we aligned to keycloak's sub
            username: str = payload.get("sub")
            if username is None:
                raise credentials_exception
            user = _get_cached_user_with_groups(username)
            if user is None or user.deleted:
                raise credentials_exception
            return user
    except jwt.exceptions.ExpiredSignatureError:
        # logger.info('token expired ')
        raise credentials_exception

    except jwt.exceptions.PyJWTError as e:
        logger.error(f'oidc user is considered as non oidc user: {e}')
        raise credentials_exception from e


def verify_jwt_with_leeway(token, db: Session, leeway=JWT_LEEWAY):
    payload = jwt.decode(
        token.access_token, JWT_SECRET_KEY, algorithms=[JWT_ALGORITHM],
        leeway=leeway, options={"require": ["sub", "exp", "iat"]},
    )
    if "res" in payload:
        raise jwt.exceptions.InvalidTokenError("Download tokens cannot be refreshed")
    username = payload["sub"]
    user = get_user_by_uname(db=db, username=username)
    if user is None or user.deleted or user.last_modified_at is None:
        raise jwt.exceptions.InvalidTokenError("Account is unavailable")
    if user.last_modified_at.timestamp() > payload["iat"]:
        raise jwt.exceptions.InvalidTokenError("Account changed after token issuance")
    return username

async def get_current_jwt_user_for_ws(token):
    try:
        payload = jwt.decode(token, JWT_SECRET_KEY, algorithms=[JWT_ALGORITHM])
        if "res" in payload:
            return
        uname: str = payload.get("sub")
        return uname
    except jwt.exceptions.PyJWTError:
        return

