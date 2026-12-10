import base64
import os
import secrets
import sys
import uuid

from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

# append path of parent dir to have joeseln_backend as module
sys.path.append(os.path.abspath(os.path.join(os.getcwd(), os.pardir)))

import datetime
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Annotated, Any, List, Optional
from urllib.parse import urlencode, urlsplit
from uuid import UUID
from sqlalchemy.exc import DBAPIError
import psycopg2
import requests

import jwt
from fastapi import (
    BackgroundTasks,
    Body,
    Depends,
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    RedirectResponse,
    JSONResponse
)
from keycloak import KeycloakOpenID
from sqlalchemy import text
from sqlalchemy.orm import Session
from sqlalchemy.exc import OperationalError

from joeseln_backend.export.pdf_options import PdfOptions

from joeseln_backend.auth.security import (
    JWT_ACCESS_TOKEN_EXPIRE_SECONDS,
    JWT_LEEWAY,
    JWT_ALGORITHM,
    JWT_SECRET_KEY,
    Token,
    TokenWithDelta,
    authenticate_user,
    create_access_token,
    get_current_user,
    verify_jwt_with_leeway,
)
from joeseln_backend.conf.base_conf import (
    APP_BASE_PATH,
    FILES_BASE_PATH,
    KEYCLOAK_CLIENT_ID,
    KEYCLOAK_CLIENT_SECRET,
    KEYCLOAK_REALM_NAME,
    KEYCLOAK_SERVER_URL,
    ORIGINS,
    PICTURES_BASE_PATH,
    TOKEN_VALIDITY,
    URL_BASE_PATH,
    TRUSTED_HOSTS,
    AUTH_CRED_LIMIT,
    ELEM_TITLE_LIMIT,
    ELEM_MAXIMUM_SIZE,
)
from joeseln_backend.database.database import SessionLocal, get_db

# does updates on the database
from joeseln_backend.database.migration_scripts import update_db_tables
from joeseln_backend.export import (
    export_file,
    export_labbook,
    export_note,
    export_picture,
)
from joeseln_backend.full_text_search import text_search

from joeseln_backend.full_text_search.typesense_service import (
    get_typesense_client,
    typesense_client,
)

from joeseln_backend.helper.db_ordering import OrderingParam
from joeseln_backend.helper.upload_limits import decompress_upload

# will create all tables if not exist
from joeseln_backend.models import models
from joeseln_backend.models.models import export_link, simple_messege_response
from joeseln_backend.models.table_creator import table_creator

# first logger
from joeseln_backend.mylogging.root_logger import logger
from joeseln_backend.services.admin_stat.admin_stat_schemas import StatResponse
from joeseln_backend.services.admin_stat.admin_stat_service import get_stat
from joeseln_backend.services.admin_user import admin_user_service
from joeseln_backend.services.comment import comment_schemas, comment_service
from joeseln_backend.services.file import (
    file_schemas,
    file_service,
    file_version_service,
)
from joeseln_backend.services.history import history_schema
from joeseln_backend.services.history.history_service import get_history
from joeseln_backend.services.labbook import (
    labbook_schemas,
    labbook_service,
    labbook_version_service,
)
from joeseln_backend.services.labbookchildelements import (
    labbookchildelement_schemas,
    labbookchildelement_service,
)
from joeseln_backend.services.note import (
    note_schemas,
    note_service,
    note_version_service,
)
from joeseln_backend.services.picture import (
    picture_schemas,
    picture_service,
    picture_version_service,
)
from joeseln_backend.services.relation import relation_schemas
from joeseln_backend.services.role.basic_roles_creator import (
    create_basic_roles,
    create_inital_admin,
)
from joeseln_backend.services.user import user_service
from joeseln_backend.services.user.user_password import (
    gui_password_change,
    gui_patch_user_password,
    guicreate_user,
)
from joeseln_backend.services.user.user_schema import (
    AdminExtended,
    GroupUserExtended,
    GuiUserCreate,
    GuiUserPatch,
    OIDCUserCreate,
    PasswordChange,
    PasswordPatch,
    User,
    UserExtended,
    UserExtendedConnected,
    UserTokenCreate,
    UserTokenCreated,
    UserTokenInfo,
    UserWithPrivileges,
)
from joeseln_backend.services.user.user_service import update_oidc_user
from joeseln_backend.services.user_to_group import (
    user_to_group_schema,
    user_to_group_service,
)
from joeseln_backend.services.user_to_group.user_to_group_service import (
    update_oidc_user_groups,
)
from joeseln_backend.ws.events import events_router, reset_user_connected_ws


@asynccontextmanager
async def lifespan(app: FastAPI):
    # check the existence of picture/file folder and r/w permission
    if not os.path.isdir(PICTURES_BASE_PATH):
        raise RuntimeError("Application cannot start: picture directory does not exist")
    elif not os.access(PICTURES_BASE_PATH, os.R_OK | os.W_OK):
        raise RuntimeError("Application cannot start: picture directory is not readable/writable")
    if not os.path.isdir(FILES_BASE_PATH):
        raise RuntimeError("Application cannot start: file directory does not exist")
    elif not os.access(FILES_BASE_PATH, os.R_OK | os.W_OK):
        raise RuntimeError("Application cannot start: file directory is not readable/writable")

    # DB startup attempt (log only)
    try:
        table_creator()
        create_basic_roles()
        create_inital_admin()
        update_db_tables()
    except OperationalError as e:
        logger.error(f"Database unavailable at startup: {e}")

    # Typesense startup attempt (log only)
    try:
        typesense_client.connect_typesense_client()
        typesense_client.create_collection()
    except Exception as e:
        logger.error(f"Typesense unavailable at startup: {e}")

    # Mark all users as disconnected
    reset_user_connected_ws()

    yield


app = FastAPI(
    lifespan=lifespan,
    docs_url=None,
    redoc_url="/api/redoc",
    max_body_size=ELEM_MAXIMUM_SIZE << 11,
    form_limits={"max_part_size": ELEM_MAXIMUM_SIZE << 11},
)


app.add_middleware(
    ProxyHeadersMiddleware,
    trusted_hosts=TRUSTED_HOSTS
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(events_router)

keycloak_openid = KeycloakOpenID(server_url=KEYCLOAK_SERVER_URL,
                                 client_id=KEYCLOAK_CLIENT_ID,
                                 realm_name=KEYCLOAK_REALM_NAME,
                                 client_secret_key=KEYCLOAK_CLIENT_SECRET)


@app.exception_handler(DBAPIError)
async def dbapi_error_handler(request: Request, exc: DBAPIError):
    return JSONResponse(
        status_code=503,
        content={"detail": "Database unavailable. Please retry later."}
    )


@app.exception_handler(psycopg2.OperationalError)
async def psycopg2_operational_error_handler(request: Request, exc):
    return JSONResponse(
        status_code=503,
        content={"detail": "Database unavailable. Please retry later."}
    )


@app.exception_handler(psycopg2.InterfaceError)
async def psycopg2_interface_error_handler(request: Request, exc):
    return JSONResponse(
        status_code=503,
        content={"detail": "Database unavailable. Please retry later."}
    )


@app.exception_handler(requests.exceptions.RequestException)
async def requests_error_handler(request: Request,
                                 exc: requests.exceptions.RequestException):
    return JSONResponse(
        status_code=503,
        content={"detail": "Typesense unavailable. Please retry later."}
    )





@app.get("/api/docs", include_in_schema=False)
async def custom_swagger_ui():
    html = get_swagger_ui_html(
        openapi_url="/openapi.json",
        title="Custom OAuth2 Swagger UI",
        swagger_ui_parameters={"persistAuthorization": True}
    )

    custom_js = """
    <script>
    window.onload = function() {
        const observer = new MutationObserver(() => {
            const modal = document.querySelector('.modal-dialog-ux');
            if (modal) {
                const hideField = (selector) => {
                    const el = modal.querySelector(selector);
                    if (el) {
                        const wrapper = el.closest('.wrapper');
                        if (wrapper) wrapper.style.display = 'none';
                    }
                };

                hideField('input#client_id');
                hideField('input#client_secret');
                hideField('select#password_type');
                hideField('input[data-name="scope"]');

                // Optional: hide labels too
                ['client_id', 'client_secret', 'password_type'].forEach(id => {
                    const label = modal.querySelector(`label[for="${id}"]`);
                    if (label) label.style.display = 'none';
                });
            }
        });

        observer.observe(document.body, { childList: true, subtree: true });
    };
    </script>
    """

    return HTMLResponse(content=html.body.decode() + custom_js, status_code=200)


@app.get("/api/health/", response_model=simple_messege_response)
def get_health(db: Session = Depends(get_db)):
    # DB runtime check
    try:
        db.execute(text("SELECT 1"))
    except Exception:
        raise HTTPException(status_code=503, detail="Database unavailable")

    # Typesense runtime check (native health endpoint)
    if not typesense_client.get_client().operations.is_healthy():
        raise HTTPException(status_code=503, detail="Typesense unavailable")

    return "ok"


@app.get("/api/stat", response_model=StatResponse)
def read_stat(db: Session = Depends(get_db),
              user: User = Depends(get_current_user)):
    stats = get_stat(db, user)
    if stats is None:
        raise HTTPException(status_code=403, detail="Statistics access denied")
    return stats


@app.get("/api/labbooks/", response_model=list[labbook_schemas.LabbookWithLen])
def read_labbooks(
    request: Request,
    ordering: OrderingParam = Query(None),
    limit: int = Query(None),
    offset: int = Query(None),
    search: str = Query(None),
    deleted: bool = Query(None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    labbooks = labbook_service.get_labbooks_from_user(db=db,
                                                      params=request.query_params._dict,
                                                      user=user)
    return labbooks


@app.patch("/api/labbooks/{labbook_pk}", response_model=labbook_schemas.Labbook)
def patch_labbook(labbook: labbook_schemas.LabbookPatch,
                  labbook_pk: UUID,
                  db: Session = Depends(get_db),
                  user: User = Depends(get_current_user)):
    # logger.info(user)
    # only for admins and groupadmins
    patched = labbook_service.patch_labbook(db=db, labbook_pk=labbook_pk,
                                            labbook=labbook, user=user)
    if patched is None:
        raise HTTPException(status_code=404, detail="Labbook not found")
    return patched


@app.get("/api/labbooks/{labbook_pk}",
         response_model=labbook_schemas.LabbookWithPrivileges)
def read_labbook(labbook_pk: UUID,
                 db: Session = Depends(get_db),
                 user: User = Depends(get_current_user)):
    # logger.info(user)
    labbook = labbook_service.get_labbook_with_privileges(db=db,
                                                          labbook_pk=labbook_pk,
                                                          user=user)
    if labbook is None:
        raise HTTPException(status_code=404, detail="Labbook not found")
    return labbook


@app.get("/api/labbooks/labbook_owner_group/", response_model=List[UUID])
def get_labbook_by_title(
        owner_group: str = Query(),
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user),
):
    # logger.info(user)
    labbook_pk = labbook_service.get_labbook_by_owner_group(db=db,
                                                            owner_group=owner_group,
                                                            user=user)
    if labbook_pk is None:
        raise HTTPException(status_code=404, detail="Labbook not found")
    return labbook_pk


@app.get("/api/labbooks/{labbook_pk}/search/",
         response_model=list[text_search.lb_search_result_type])
def search_in_labbook(
        labbook_pk: UUID,
        search: str = Query(),
        db: Session = Depends(get_db),
        typesense_client=Depends(get_typesense_client),
        user: User = Depends(get_current_user),
):
    # logger.info(user)
    result = text_search.search_in_labbook(
        db=db, labbook_pk=labbook_pk, search_text=search, user=user,
        typesense=typesense_client
    )

    if result is None:
        raise HTTPException(status_code=404, detail="Labbook not found")
    return result



@app.get("/api/labbooks/{labbook_pk}/add_pdf_export_task")
async def export_labbook_content(
    labbook_pk: UUID,
    containTypes: Optional[List[int]] = Query(None),
    users: Optional[List[int]] = Query(None),
    startTime: Optional[datetime.datetime] = None,
    endTime: Optional[datetime.datetime] = None,
    db: Session = Depends(get_db),
    background_tasks: BackgroundTasks = None,
    user: User = Depends(get_current_user),
):
    if not labbook_service.check_for_labbook_access(
            db=db, labbook_pk=labbook_pk, user=user):
        raise HTTPException(status_code=403)
    export_identifier = str(uuid.uuid4())
    export_filter = labbook_schemas.ExportFilter(
        containTypes=containTypes, users=users, startTime=startTime, endTime=endTime
    )
    background_tasks.add_task(
        export_labbook.get_export_data,
        db=db,
        user=user,
        export_identifier=export_identifier,
        export_filter=export_filter,
        pdf_options=PdfOptions(),
        lb_pk=labbook_pk,
        background_tasks=background_tasks,
    )
    return {"identifier": export_identifier}


@app.get("/api/labbooks/get_export/{identifier}")
def stream_export_response(
    identifier: str,
    user: User = Depends(get_current_user),
    background_tasks: BackgroundTasks = None,
):
    return export_labbook.stream_export_response(identifier, background_tasks)


@app.get("/api/labbooks/{labbook_pk}/add_zip_export_task")
def export_labbook_content_zip(
        labbook_pk: UUID,
        containTypes: Optional[List[int]] = Query(None),
        users: Optional[List[int]] = Query(None),
        startTime: Optional[datetime.datetime] = None,
        endTime: Optional[datetime.datetime] = None,
        not_instr_csv_all: Optional[bool] = None,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user),
        background_tasks: BackgroundTasks = None
):
    if not labbook_service.check_for_labbook_access(
            db=db, labbook_pk=labbook_pk, user=user):
        raise HTTPException(status_code=403)
    export_identifier = str(uuid.uuid4())
    export_filter = labbook_schemas.ExportFilter(containTypes=containTypes,
                                                 users=users,
                                                 startTime=startTime,
                                                 endTime=endTime,
                                                 not_instr_csv_all= not_instr_csv_all,)
    background_tasks.add_task(
        export_labbook.create_export_zip_file,
        db=db,
        labbook_pk=labbook_pk,
        user=user,
        export_identifier=export_identifier,
        export_filter=export_filter,
    )
    return {"identifier": export_identifier}


@app.get("/api/labbooks/{labbook_pk}/add_lxf_export_task")
def export_labbook_content_lxf(
        labbook_pk: UUID,
        containTypes: Optional[List[int]] = Query(None),
        users: Optional[List[int]] = Query(None),
        startTime: Optional[datetime.datetime] = None,
        endTime: Optional[datetime.datetime] = None,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user),
        background_tasks: BackgroundTasks = None
):
    if not labbook_service.check_for_labbook_access(
            db=db, labbook_pk=labbook_pk, user=user):
        raise HTTPException(status_code=403)
    export_identifier = str(uuid.uuid4())
    export_filter = labbook_schemas.ExportFilter(containTypes=containTypes,
                                                 users=users,
                                                 startTime=startTime,
                                                 endTime=endTime, )
    background_tasks.add_task(
        export_labbook.get_lxf_export_data,
        db=db,
        labbook_pk=labbook_pk,
        user=user,
        export_identifier=export_identifier,
        export_filter=export_filter,
    )
    return {"identifier": export_identifier}


@app.post("/api/labbooks/", response_model=labbook_schemas.Labbook)
def create_labbook(labbook: labbook_schemas.LabbookCreate,
                   db: Session = Depends(get_db),
                   user: User = Depends(get_current_user)):
    # logger.info(user)
    # only for admins
    new_lb = labbook_service.create_labbook(db=db, labbook=labbook, user=user)
    if new_lb:
        return new_lb
    else:
        raise HTTPException(status_code=500, detail="Labbook creation failed")


@app.patch("/api/labbooks/{labbook_pk}/soft_delete/",
           response_model=labbook_schemas.Labbook)
def soft_delete_labbook(
        labbook_pk: UUID,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # admin notes can only be deleted  by admins or groupadmins
    db_labbook = labbook_service.gui_soft_delete_labbook(db=db,
                                                         labbook_uuid=labbook_pk,
                                                         user=user)
    if db_labbook is None:
        raise HTTPException(status_code=404, detail="Labbook not found")
    return db_labbook


@app.patch("/api/labbooks/{labbook_pk}/restore/",
           response_model=labbook_schemas.Labbook)
def restore_labbook(
        labbook_pk: UUID,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    db_labbook = labbook_service.gui_restore_labbook(db=db,
                                                     labbook_uuid=labbook_pk,
                                                     user=user)
    if db_labbook is None:
        raise HTTPException(status_code=404, detail="Labbook not found")
    return db_labbook


@app.get("/api/labbooks/{labbook_pk}/elements/",
         response_model=list[labbookchildelement_schemas.Labbookchildelement_List])
def read_labbook_elems(labbook_pk: UUID,
                       db: Session = Depends(get_db),
                       user: User = Depends(get_current_user)):
    # logger.info(user)
    lb_elements = labbookchildelement_service.get_lb_childelements_from_user(
        db=db,
        labbook_pk=labbook_pk,
        as_export=False, user=user)
    if lb_elements is None:
        raise HTTPException(status_code=404, detail="LabbookElems not found")
    return lb_elements


@app.get("/api/labbooks/{labbook_pk}/elements_table/",
         response_model=list[
             labbookchildelement_schemas.LabbookchildelementTableView])
def read_labbook_elems_table(labbook_pk: UUID,
                             request: Request,
                             db: Session = Depends(get_db),
                             user: User = Depends(get_current_user)):
    # logger.info(user)
    lb_elements = labbookchildelement_service.get_lb_childelements_from_user_for_tableview(
        db=db,
        labbook_id=labbook_pk,
        params=dict(request.query_params), user=user)
    if lb_elements is None:
        raise HTTPException(status_code=404, detail="LabbookElems not found")
    return lb_elements


@app.post("/api/labbooks/{labbook_pk}/elements/",
          response_model=labbookchildelement_schemas.Labbookchildelement)
async def create_labbook_elem(
    labbook_pk: UUID,
    elem: labbookchildelement_schemas.Labbookchildelement_Create,
    db: Session = Depends(get_db),
    typesense_client=Depends(get_typesense_client),
    user: User = Depends(get_current_user),
):
    # logger.info(user)
    # all groupmembers
    lb_element = labbookchildelement_service.create_lb_childelement(
        db=db,
        labbook_pk=labbook_pk,
        labbook_childelem=elem,
        user=user,
        typesense=typesense_client,
        cloned=elem.cloned
    )
    if lb_element is None:
        raise HTTPException(status_code=404, detail="LabbookElem not found")
    return lb_element


@app.patch("/api/labbooks/{labbook_pk}/elements/{element_pk}/",
           response_model=simple_messege_response)
async def patch_labbook_elem_height(
        labbook_pk: UUID,
        element_pk: UUID,
        elem: labbookchildelement_schemas.Labbookchildelement_PatchHeight,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user),
):
    # logger.info(user)
    # all groupmembers
    message = labbookchildelement_service.patch_lb_childelement_height(
        db=db,
        labbook_pk=labbook_pk,
        element_pk=element_pk,
        labbook_childelem=elem,
        user=user
    )
    if message is None:
        raise HTTPException(status_code=404, detail="LabbookElem not found")
    return message


@app.post(
    "/api/labbooks/{labbook_pk}/elements/bottom",
    response_model=labbookchildelement_schemas.Labbookchildelement,
)
async def create_labbook_elem_bottom(
        labbook_pk: UUID,
        elem: labbookchildelement_schemas.Labbookchildelement_CreateRow,
        db: Session = Depends(get_db),
        typesense_client=Depends(get_typesense_client),
        user: User = Depends(get_current_user),
):
    lb_element = labbookchildelement_service.create_lb_childelement_bottom(
        db=db,
        labbook_pk=labbook_pk,
        labbook_childelem=elem,
        user=user,
        typesense=typesense_client,
    )
    if lb_element is None:
        raise HTTPException(status_code=404, detail="LabbookElem not found")
    return lb_element


@app.post(
    "/api/labbooks/{labbook_pk}/elements/row",
    response_model=labbookchildelement_schemas.Labbookchildelement,
)
async def create_labbook_elem_at_row(
        labbook_pk: UUID,
        elem: labbookchildelement_schemas.Labbookchildelement_CreateRow,
        db: Session = Depends(get_db),
        typesense_client=Depends(get_typesense_client),
        user: User = Depends(get_current_user),
):
    lb_element = labbookchildelement_service.create_lb_childelement_row(
        db=db,
        labbook_pk=labbook_pk,
        labbook_childelem=elem,
        user=user,
        typesense=typesense_client,
    )
    if lb_element is None:
        raise HTTPException(status_code=404, detail="LabbookElem not found")
    return lb_element


@app.put(
    "/api/labbooks/{labbook_pk}/elements/update_all/",
    response_model=simple_messege_response,
)
async def update_labbook_elements(
        labbook_pk: str,
        elems: list[labbookchildelement_schemas.Labbookchildelement_Update],
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    # all groupmembers
    if labbookchildelement_service.update_all_lb_childelements(
        db=db, labbook_childelems=elems, labbook_pk=labbook_pk, user=user
    ):
        return "ok"
    else:
        raise HTTPException(status_code=404, detail="LabbookElems not found")


@app.get("/api/labbooks/{labbook_pk}/history/",
         response_model=list[history_schema.ElemHistory])
def get_labbook_history(
        labbook_pk: UUID,
        search: str | None = Query(None),
        limit: int = Query(None, ge=0),
        offset: int = Query(None, ge=0),
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    # for all users
    db_labbook = db.query(models.Labbook).get(labbook_pk)
    if db_labbook is None:
        raise HTTPException(status_code=404, detail="Labbook not found")
    return get_history(db=db, elem_id=labbook_pk, user=user,
                       object_model=models.Labbook,
                       search=search, limit=limit, offset=offset)


@app.get("/api/labbooks/{labbook_pk}/versions/",
         response_model=list[labbook_schemas.LabbookVersion])
def get_labbook_versions(
        labbook_pk: UUID,
        limit: int = Query(None, ge=0),
        offset: int = Query(None, ge=0),
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    # for all users
    versions = labbook_version_service.get_all_labbook_versions(db=db,
                                                                labbook_pk=labbook_pk,
                                                                user=user, limit=limit, offset=offset)
    if versions is None:
        raise HTTPException(status_code=404, detail="Labbook not found")
    return versions


@app.post("/api/labbooks/{labbook_pk}/versions/",
          response_model=labbook_schemas.Labbook)
def add_labbook_version(
        summary: labbook_schemas.LabbookVersionSummary,
        labbook_pk: UUID,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    # only for admins and groupadmins
    lb_added = labbook_version_service.add_labbook_version(db=db,
                                                           labbook_pk=labbook_pk,
                                                           summary=summary.summary,
                                                           restored_metadata=None,
                                                           user=user)
    if lb_added is None:
        raise HTTPException(status_code=404, detail="Labbook not found")
    return lb_added
    # DONE


@app.post(
    "/api/labbooks/{labbook_pk}/versions/{version_pk}/restore/",
    response_model=labbook_schemas.Labbook,
)
def restore_labbook_version(
        labbook_pk: UUID,
        version_pk: str,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    # only for admins and groupadmins
    lb_restored = labbook_version_service.restore_labbook_version(db=db,
                                                                  labbook_pk=labbook_pk,
                                                                  version_pk=version_pk,
                                                                  user=user)
    if lb_restored is None:
        raise HTTPException(status_code=404, detail="Labbook not found")
    return lb_restored


@app.get("/api/labbooks/{labbook_pk}/versions/{version_pk}/preview/",
         response_model=labbook_schemas.LabbookPreviewVersion)
def preview_labbook_version(
        labbook_pk: UUID,
        version_pk: UUID,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    # only for admins and groupadmins
    lb_metadata = labbook_version_service.get_labbook_version_metadata(
        db=db,
        version_pk=version_pk,
        labbook_pk=labbook_pk,
        user=user)
    if lb_metadata is None:
        raise HTTPException(status_code=404, detail="Labbook not found")
    return lb_metadata


@app.get("/api/labbooks/note_aside/{elem_pk}/", response_model=bool)
def create_for_note_aside(
        elem_pk: UUID,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user),
        typesense=Depends(get_typesense_client)):
    # logger.info(user)
    return labbook_service.create_note_aside(db=db, element_pk=elem_pk,
                                             user=user,
                                             typesense_client=typesense)


@app.get("/api/labbooks/note_below/{elem_pk}/", response_model=bool)
def create_note_below(
        elem_pk: UUID,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user),
        typesense=Depends(get_typesense_client)):
    # logger.info(user)
    return labbook_service.create_note_below(db=db, element_pk=elem_pk,
                                             user=user,
                                             typesense_client=typesense)


@app.post("/api/notes/",
          response_model=note_schemas.Note)
def create_note(
        elem: note_schemas.NoteCreate,
        db: Session = Depends(get_db),
        typesense_client=Depends(get_typesense_client),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    # for all users
    db_note = note_service.create_note(db=db, note=elem, user=user,
                                       typesense=typesense_client)
    if db_note is None:
        raise HTTPException(status_code=500, detail="Note creation failed")
    return db_note


@app.get("/api/notes/",
         response_model=list[note_schemas.NoteWithLbTitle])
def read_notes(
    request: Request,
    ordering: OrderingParam = Query(None),
    limit: int = Query(None),
    offset: int = Query(None),
    search: str = Query(None),
    deleted: bool = Query(None),
    labook_id: UUID = Query(None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    # logger.info(user)
    # for all users with corresponding labbook access
    db_notes = note_service.get_all_notes(db=db,
                                          params=request.query_params._dict,
                                          user=user)
    return db_notes


@app.patch("/api/notes/{note_pk}/",
           response_model=note_schemas.Note)
def patch_note(
        note_pk: UUID,
        elem: note_schemas.NotePatch,
        db: Session = Depends(get_db),
        typesense_client = Depends(get_typesense_client),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    # admin notes can only be patched by admins
    db_note = note_service.update_note(db=db, note_pk=note_pk, note=elem,
                                       user=user, typesense=typesense_client)

    if db_note is None:
        raise HTTPException(status_code=404, detail="Note not found")
    return db_note


@app.patch("/api/notes/{note_pk}/soft_delete/",
           response_model=note_schemas.Note)
def soft_delete_note(
        note_pk: UUID,
        labbook_data: labbookchildelement_schemas.Labbookchildelement_Delete,
        db: Session = Depends(get_db),
        typesense_client = Depends(get_typesense_client),
        user: User = Depends(get_current_user)):
    # admin notes can only be deleted  by admins or groupadmins
    db_note = note_service.soft_delete_note(db=db, note_pk=note_pk,
                                            labbook_data=labbook_data,
                                            user=user, typesense=typesense_client)
    if db_note is None:
        raise HTTPException(status_code=404, detail="Note not found")
    return db_note


@app.patch("/api/notes/{note_pk}/restore/",
           response_model=note_schemas.Note)
def restore_note(
        note_pk: UUID,
        restored_row: Optional[int] = Query(None),
        db: Session = Depends(get_db),
        typesense_client = Depends(get_typesense_client),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    # admin notes can only be restored  by admins or groupadmins
    db_note = note_service.restore_note(db=db, note_pk=note_pk, user=user, typesense=typesense_client, restored_row=restored_row)
    if db_note is None:
        raise HTTPException(status_code=404, detail="Note not found")
    return db_note


@app.patch("/api/notes/{note_pk}/hidden_delete/",
           response_model=note_schemas.Note)
def hidden_delete_note(
        note_pk: UUID,
        hidden_delete: labbookchildelement_schemas.Toggle_Hidden_Delete,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # admin notes can only be deleted  by admins or groupadmins
    db_note = note_service.hidden_delete_note(db=db, note_pk=note_pk,
                                              hidden_delete=hidden_delete,
                                              user=user)
    if db_note is None:
        raise HTTPException(status_code=404, detail="Note not found")
    return db_note


@app.get("/api/notes/{note_pk}/",
         response_model=note_schemas.NoteWithPrivileges)
def get_note(
    response: Response,
    note_pk: UUID,
    ignore_etag: bool = Query(False),
    If_None_Match: Annotated[str | None, Header()] = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    # logger.info(user)
    db_note = note_service.get_note_with_privileges(
        db=db,
        note_pk=note_pk,
        user=user,
        etag=None if ignore_etag else If_None_Match
    )
    if db_note is None:
        raise HTTPException(status_code=404, detail="Note not found")

    response.headers['ETag'] = f"{db_note['note'].id}-{db_note['note'].last_modified_at}"
    return db_note


@app.get("/api/notes/{note_pk}/export/",
         response_class=FileResponse)
async def export_note_content(
    jwt: str,
    note_pk: UUID,
    db: Session = Depends(get_db),
):
    # logger.info(user)
    dwldable_note = await  export_note.get_export_data(db=db, note_pk=note_pk, jwt=jwt, pdf_options=PdfOptions())
    if dwldable_note is None:
        raise HTTPException(status_code=404, detail="Note not found")
    return dwldable_note


@app.get("/api/notes/{note_pk}/get_export_link/", response_model=export_link)
def export_link__note(
        note_pk: UUID,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    export_link = note_service.get_note_export_link(db=db, note_pk=note_pk,
                                                    user=user)
    if export_link is None:
        raise HTTPException(status_code=404, detail="Note not found")
    return export_link


@app.get("/api/notes/{note_pk}/history/",
         response_model=list[history_schema.ElemHistory])
def get_note_history(
        note_pk: UUID,
        search: str | None = Query(None),
        limit: int = Query(None, ge=0),
        offset: int = Query(None, ge=0),
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    return get_history(db=db, elem_id=note_pk, user=user,
                       object_model=models.Note,
                       search=search, limit=limit, offset=offset)


@app.get("/api/notes/{note_pk}/versions/",
         response_model=list[note_schemas.NoteVersion])
async def get_note_versions(
        note_pk: UUID,
        limit: int = Query(None, ge=0),
        offset: int = Query(None, ge=0),
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    note_versions = note_version_service.get_all_note_versions(db=db,
                                                               note_pk=note_pk,
                                                               user=user, limit=limit, offset=offset)
    if note_versions is None:
        raise HTTPException(status_code=404, detail="Note not found")
    return note_versions


@app.post("/api/notes/{note_pk}/versions/", response_model=note_schemas.Note)
def add_note_version(
        summary: note_schemas.NoteVersionSummary,
        note_pk: UUID,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    db_note = note_version_service.add_note_version(db=db,
                                                    note_pk=note_pk,
                                                    summary=summary.summary,
                                                    user=user)[0]
    if db_note is None:
        raise HTTPException(status_code=404, detail="Note not found")
    return db_note


@app.post(
    "/api/notes/{note_pk}/versions/{version_pk}/restore/",
    response_model=note_schemas.Note,
)
async def restore_note_version(
        note_pk: UUID,
        version_pk: str,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    db_note = note_version_service.restore_note_version(db=db, note_pk=note_pk,
                                                        version_pk=version_pk,
                                                        user=user)
    if db_note is None:
        raise HTTPException(status_code=404, detail="Note not found")
    return db_note


@app.get("/api/notes/{note_pk}/versions/{version_pk}/preview/",
         response_model=note_schemas.NotePreviewVersion)
async def preview_note_version(
        note_pk: UUID,
        version_pk: UUID,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    version_metadata = note_version_service.get_note_version_metadata(db=db,
                                                                      note_pk=note_pk,
                                                                      version_pk=version_pk,
                                                                      user=user)

    if version_metadata is None:
        raise HTTPException(status_code=404, detail="Note not found")
    return version_metadata


@app.get("/api/notes/{note_pk}/relations/",
         response_model=list[relation_schemas.Relation])
def get_note_relations(
        request: Request,
        note_pk: UUID,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    return note_service.get_note_relations(db=db, note_pk=note_pk,
                                           params=request.query_params._dict,
                                           user=user)




@app.delete(
    "/api/notes/{note_pk}/relations/{relation_pk}/",
    response_model=simple_messege_response,
)
def delete_note_relation(
    note_pk: UUID,
    relation_pk: UUID,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if note_service.delete_note_relation(
        db=db, note_pk=note_pk, relation_pk=relation_pk, user=user
    ):

        return "ok"
    return "nok"


@app.post("/api/pictures/", response_model=picture_schemas.Picture)
async def upload_image(
        request: Request,
        title: Annotated[str, Form(..., max_length=ELEM_TITLE_LIMIT)],
        background_image: Annotated[UploadFile | None, File()] = None,
        db: Session = Depends(get_db),
        tsClient=Depends(get_typesense_client),
        user: User = Depends(get_current_user),
):
    # logger.info(user)
    async with request.form() as form:
        # picture upload from instrument without canvas content
        if background_image:
            contents = await background_image.read()
            ret_vals = picture_service.process_picture_upload_form(form=form,
                                                                   db=db,
                                                                   tsClient=tsClient,
                                                                   contents=contents,
                                                                   user=user)
        # sketch upload for creating via gui and copy via gui
        else:
            ret_vals = await picture_service.process_sketch_upload_form(
                form=form,
                db=db,
                tsClient=tsClient,
                user=user)

        if ret_vals is None:
            raise HTTPException(status_code=500, detail="Picture creation failed")

        return ret_vals


@app.post("/api/pictures/clone/", response_model=picture_schemas.Picture)
async def clone_image(
        payload: picture_schemas.PictureClonePayload,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user),
):
    # logger.info(user)
    bi_img_contents = (
        base64.b64decode(payload.background_image_b64)
        if payload.background_image_b64 else None
    )

    info_text = None
    if payload.info_gzip_b64:
        info_bytes = base64.b64decode(payload.info_gzip_b64)
        info_text = decompress_upload(info_bytes)

    db_picture = picture_service.clone_picture(
        db=db,
        bi_img_contents=bi_img_contents,
        info=info_text,
        user=user
    )

    return db_picture


@app.get("/api/pictures/",
         response_model=list[picture_schemas.PictureWithLbTitle])
def read_pictures(
    request: Request,
    ordering: OrderingParam = Query(None),
    limit: int = Query(None),
    offset: int = Query(None),
    search: str = Query(None),
    deleted: bool = Query(None),
    labbook_id: UUID = Query(None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    # logger.info(user)
    db_pictures = picture_service.get_all_pictures(db=db,
                                                   params=request.query_params._dict,
                                                   user=user)
    return db_pictures


@app.get("/api/pictures/{picture_pk}/",
         response_model=picture_schemas.PictureWithPrivileges)
def get_picture(
    response: Response,
    picture_pk: UUID,
    ignore_etag: bool = Query(False),
    If_None_Match: Annotated[str | None, Header()] = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    # logger.info(user)
    db_picture = picture_service.get_picture_with_privileges(
        db=db,
        picture_pk=picture_pk,
        user=user,
        If_None_Match = None if ignore_etag else If_None_Match
    )

    if db_picture is None:
        raise HTTPException(status_code=404, detail="Picture not found")

    response.headers["ETag"] = db_picture["etag"]
    return db_picture['content']


@app.get("/api/pictures/{picture_pk}/bi_download/", response_class=FileResponse)
def get_bi_picture(jwt: str, picture_pk: UUID, db: Session = Depends(get_db)):
    bi_picture = picture_service.build_bi_download_response(
        picture_pk=picture_pk, db=db, jwt=jwt
    )
    if bi_picture is None:
        raise HTTPException(status_code=404, detail="Picture not found")
    return bi_picture



@app.get("/api/pictures/{picture_pk}/export/",
         response_class=FileResponse)
async def export_picture_content(
    jwt: str,
    picture_pk: UUID,
    db: Session = Depends(get_db),
):
    # logger.info(user)
    dwldable_pic = await export_picture.get_export_data(db=db, picture_pk=picture_pk, jwt=jwt, pdf_options=PdfOptions())
    if dwldable_pic is None:
        raise HTTPException(status_code=404, detail="Picture not found")
    return dwldable_pic


@app.get("/api/pictures/{picture_pk}/get_export_link/", response_model=export_link)
def export_link_picture(
        picture_pk: UUID,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    export_link = picture_service.get_picture_export_link(db=db,
                                                          picture_pk=picture_pk,
                                                          user=user)
    if export_link is None:
        raise HTTPException(status_code=404, detail="Picture not found")

    return export_link


@app.patch("/api/pictures/{picture_pk}/soft_delete/",
           response_model=picture_schemas.Picture)
def soft_delete_picture(
    picture_pk: UUID,
    labbook_data: labbookchildelement_schemas.Labbookchildelement_Delete,
    db: Session = Depends(get_db),
    client=Depends(get_typesense_client),
    user: User = Depends(get_current_user),
):
    # logger.info(user)
    db_pic = picture_service.soft_delete_picture(
        db=db,
        tsClient=client,
        picture_pk=picture_pk,
        labbook_data=labbook_data,
        user=user,
    )
    if db_pic is None:
        raise HTTPException(status_code=404, detail="Picture not found")

    return db_pic


@app.patch("/api/pictures/{picture_pk}/restore/",
           response_model=picture_schemas.Picture)
def restore_picture(
        picture_pk: UUID,
        restored_row: Optional[int] = Query(None),
        db: Session = Depends(get_db),
        client=Depends(get_typesense_client),
        user: User = Depends(get_current_user),
):
    # logger.info(user)
    db_pic = picture_service.restore_picture(
        db=db, tsClient=client, picture_pk=picture_pk, user=user, restored_row=restored_row
    )
    if db_pic is None:
        raise HTTPException(status_code=404, detail="Picture not found")

    return db_pic


@app.patch("/api/pictures/{picture_pk}/hidden_delete/",
           response_model=picture_schemas.Picture)
def hidden_delete_picture(
        picture_pk: UUID,
        hidden_delete: labbookchildelement_schemas.Toggle_Hidden_Delete,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user),
):
    # logger.info(user)
    db_pic = picture_service.hidden_delete_picture(
        db=db,
        picture_pk=picture_pk,
        hidden_delete=hidden_delete,
        user=user,
    )
    if db_pic is None:
        raise HTTPException(status_code=404, detail="Picture not found")

    return db_pic


@app.patch("/api/pictures/{picture_pk}/title/",
           response_model=picture_schemas.Picture)
def update_title_picture(
        pic_payload: picture_schemas.UpdatePictureTitle,
        picture_pk: UUID,
        db: Session = Depends(get_db),
        tsClient=Depends(get_typesense_client),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    db_pic = picture_service.update_title(db=db, tsClient=tsClient, picture_pk=picture_pk,
                                          user=user, pic_payload=pic_payload)
    if db_pic is None:
        raise HTTPException(status_code=404, detail="Picture not found")

    return db_pic


@app.patch("/api/pictures/{picture_pk}/canvas_content/",
           response_model=picture_schemas.Picture)
def update_canvas_content_picture(
        pic_payload: picture_schemas.PictureUpload,
        picture_pk: UUID,
        db: Session = Depends(get_db),
        tsClient = Depends(get_typesense_client),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    db_pic = picture_service.update_canvas_content(db=db,
                                                   tsClient=tsClient,
                                                   picture_pk=picture_pk,
                                                   user=user,
                                                   pic_payload=pic_payload)
    if db_pic is None:
        raise HTTPException(status_code=404, detail="Picture not found")

    return db_pic


@app.get("/api/pictures/{picture_pk}/canvas_content/",
           response_model=picture_schemas.PictureCanvas)
def get_canvas_content_picture(
        picture_pk: UUID,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    db_pic = picture_service.get_canvas_content(db=db, picture_pk=picture_pk,
                                                   user=user)
    if db_pic is None:
        raise HTTPException(status_code=404, detail="Picture not found")

    return db_pic



@app.get("/api/pictures/{picture_pk}/history/",
         response_model=list[history_schema.ElemHistory])
def get_picture_history(
        picture_pk: UUID,
        search: str | None = Query(None),
        limit: int = Query(None, ge=0),
        offset: int = Query(None, ge=0),
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    return get_history(db=db, elem_id=picture_pk, user=user,
                       object_model=models.Picture,
                       search=search, limit=limit, offset=offset)


@app.get("/api/pictures/{picture_pk}/versions/",
         response_model=list[picture_schemas.PictureVersion])
def get_picture_versions(
        picture_pk: UUID,
        limit: int = Query(None, ge=0),
        offset: int = Query(None, ge=0),
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    picture_versions = picture_version_service.get_all_picture_versions(db=db,
                                                                        picture_pk=picture_pk,
                                                                        user=user, limit=limit, offset=offset)
    if picture_versions is None:
        raise HTTPException(status_code=404, detail="Picture not found")
    return picture_versions


@app.post("/api/pictures/{picture_pk}/versions/",
          response_model=picture_schemas.Picture)
def add_picture_version(
        summary: picture_schemas.PictureVersionSummary,
        picture_pk: UUID,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    picture_version = picture_version_service.add_picture_version(db=db,
                                                                  picture_pk=picture_pk,
                                                                  summary=summary.summary,
                                                                  user=user)[
        0]

    if picture_version is None:
        raise HTTPException(status_code=404, detail="Picture not found")
    return picture_version


@app.post(
    "/api/pictures/{picture_pk}/versions/{version_pk}/restore/",
    response_model=picture_schemas.Picture,
)
def restore_picture_version(
        picture_pk: UUID,
        version_pk: str,
        payload: Any = Body(None),
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    db_picture = picture_version_service.restore_picture_version(db=db,
                                                                 picture_pk=picture_pk,
                                                                 version_pk=version_pk,
                                                                 user=user)
    if db_picture is None:
        raise HTTPException(status_code=404, detail="Picture not found")
    return db_picture


@app.get("/api/pictures/{picture_pk}/versions/{version_pk}/preview/",
         response_model=picture_schemas.PicturePreviewVersion)
def preview_picture_version(
        picture_pk: UUID,
        version_pk: UUID,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    version_metadata = picture_version_service.get_picture_version_metadata(
        db=db,
        picture_pk=picture_pk,
        version_pk=version_pk,
        user=user)

    if version_metadata is None:
        raise HTTPException(status_code=404, detail="Picture not found")
    return version_metadata


@app.get("/api/pictures/{picture_pk}/relations/",
         response_model=list[relation_schemas.Relation])
def get_picture_relations(
        request: Request,
        picture_pk: UUID,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    return picture_service.get_picture_relations(db=db, picture_pk=picture_pk,
                                                 params=request.query_params._dict,
                                                 user=user)


@app.delete(
    "/api/pictures/{picture_pk}/relations/{relation_pk}/",
    response_model=simple_messege_response,
)
def delete_picture_relation(
    picture_pk: UUID,
    relation_pk: UUID,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if picture_service.delete_picture_relation(
        db=db, picture_pk=picture_pk, relation_pk=relation_pk, user=user
    ):
        return "ok"
    return "nok"


@app.post("/api/files/", response_model=file_schemas.File)
async def upload_file(
    request: Request,
    title: Annotated[str, Form(..., max_length=ELEM_TITLE_LIMIT)],
    name: Annotated[str, Form(...)],
    path: Annotated[UploadFile, File()],
    description: Annotated[str | None, Form(...)] = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    # logger.info(user)
    async with request.form() as form:
        contents = await path.read()
        ret_vals = file_service.process_file_upload_form(form=form, db=db,
                                                         contents=contents,
                                                         user=user)

        if ret_vals is None:
            raise HTTPException(status_code=500, detail="File creation failed")

        return ret_vals


@app.post("/api/files/clone/", response_model=file_schemas.File)
async def clone_file(
        payload: file_schemas.FileClonePayload,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user),

):
    # Decode file bytes
    file_contents = (
        base64.b64decode(payload.path_b64)
        if payload.path_b64 else None
    )

    if payload.info_gzip_b64:
        info_bytes = base64.b64decode(payload.info_gzip_b64)
        info_text = decompress_upload(info_bytes)
    else:
        # If frontend sends plain text instead of gzip
        info_text = payload.info

    db_file = file_service.clone_file(
        db=db,
        contents=file_contents,
        info=info_text,
        user=user
    )

    return db_file


@app.post("/api/files/lxf_clone/", response_model=file_schemas.File)
async def lxf_clone_file(
        payload: file_schemas.FileClonePayload,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user),

):
    # Decode file bytes
    file_contents = (
        base64.b64decode(payload.path_b64)
        if payload.path_b64 else None
    )

    if payload.info_gzip_b64:
        info_bytes = base64.b64decode(payload.info_gzip_b64)
        info_text = decompress_upload(info_bytes)
    else:
        # If frontend sends plain text instead of gzip
        info_text = payload.info

    db_file = file_service.clone_lxf_file(
        db=db,
        contents=file_contents,
        info=info_text,
        user=user
    )

    return db_file


@app.get("/api/files/",
         response_model=list[file_schemas.FileWithLbTitle])
def read_files(
        request: Request,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    db_files = file_service.get_all_files(db=db,
                                          params=request.query_params._dict,
                                          user=user)

    return db_files


@app.patch("/api/files/{file_pk}", response_model=file_schemas.File)
def patch_file(
        elem: file_schemas.FilePatch,
        file_pk: UUID,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    file_reponse = file_service.update_file(file_pk=file_pk, db=db, elem=elem,
                                            user=user)
    if file_reponse is None:
        raise HTTPException(status_code=404, detail="File not found")
    return file_reponse


@app.get("/api/files/{file_pk}", response_model=file_schemas.FileWithPrivileges)
def get_file(
        file_pk: UUID,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    file_response = file_service.get_file_with_privileges(db=db,
                                                          file_pk=file_pk,
                                                          user=user)

    if file_response is None:
        raise HTTPException(status_code=404, detail="File not found")

    return file_response


@app.get("/api/files/{file_pk}/download",
         response_class=FileResponse)
def download_file(
        request: Request,
        file_pk: UUID,
        db: Session = Depends(get_db),
):
    # logger.info(user)
    dwldable_file = file_service.build_file_download_response(file_pk=file_pk,
                                                              db=db,
                                                              jwt=
                                                              request.query_params._dict[
                                                                  'jwt'])

    if dwldable_file is None:
        raise HTTPException(status_code=404, detail="File not found")
    return dwldable_file


@app.get("/api/files/{file_pk}/export/",
         response_class=FileResponse)
def export_file_content(
        request: Request,
        file_pk: UUID,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    dwldable_file = export_file.get_export_data(db=db, file_pk=file_pk,
                                                jwt=request.query_params._dict
                                                ['jwt'], pdf_options=PdfOptions())
    if dwldable_file is None:
        raise HTTPException(status_code=404, detail="File not found")

    return dwldable_file


@app.get("/api/files/{file_pk}/get_export_link/", response_model=export_link)
def export_link_file(
        request: Request,
        file_pk: UUID,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    export_link = file_service.get_file_export_link(db=db, file_pk=file_pk,
                                                    user=user)
    if export_link is None:
        raise HTTPException(status_code=404, detail="File not found")
    return export_link


@app.patch("/api/files/{file_pk}/soft_delete/",
           response_model=file_schemas.File)
def soft_delete_file(
        file_pk: UUID,
        labbook_data: labbookchildelement_schemas.Labbookchildelement_Delete,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    db_file = file_service.soft_delete_file(db=db, file_pk=file_pk,
                                            labbook_data=labbook_data,
                                            user=user)
    if db_file is None:
        raise HTTPException(status_code=404, detail="File not found")
    return db_file


@app.patch("/api/files/{file_pk}/restore/",
           response_model=file_schemas.File)
def restore_file(
        file_pk: UUID,
        restored_row: Optional[int] = Query(None),
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    db_file = file_service.restore_file(db=db, file_pk=file_pk, user=user, restored_row=restored_row)
    if db_file is None:
        raise HTTPException(status_code=404, detail="File not found")
    return db_file


@app.patch("/api/files/{file_pk}/hidden_delete/",
           response_model=file_schemas.File)
def hidden_delete_file(
        file_pk: UUID,
        hidden_delete: labbookchildelement_schemas.Toggle_Hidden_Delete,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    db_file = file_service.hidden_delete_file(db=db, file_pk=file_pk,
                                            hidden_delete=hidden_delete,
                                            user=user)
    if db_file is None:
        raise HTTPException(status_code=404, detail="File not found")
    return db_file


@app.get("/api/files/{file_pk}/history/",
         response_model=list[history_schema.ElemHistory])
def get_file_history(
        file_pk: UUID,
        search: str | None = Query(None),
        limit: int = Query(None, ge=0),
        offset: int = Query(None, ge=0),
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    return get_history(db=db, elem_id=file_pk, user=user,
                       object_model=models.File,
                       search=search, limit=limit, offset=offset)


@app.get("/api/files/{file_pk}/versions/",
         response_model=list[file_schemas.FileVersion])
def get_file_versions(
        file_pk: UUID,
        limit: int = Query(None, ge=0),
        offset: int = Query(None, ge=0),
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    file_versions = file_version_service.get_all_file_versions(db=db,
                                                               file_pk=file_pk,
                                                               user=user, limit=limit, offset=offset)
    if file_versions is None:
        raise HTTPException(status_code=404, detail="File not found")
    return file_versions


@app.post("/api/files/{file_pk}/versions/", response_model=file_schemas.File)
def add_file_version(
        summary: file_schemas.FileVersionSummary,
        file_pk: UUID,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    file_version = file_version_service.add_file_version(db=db, file_pk=file_pk,
                                                         summary=summary.summary,
                                                         user=user)[0]
    if file_version is None:
        raise HTTPException(status_code=404, detail="File not found")
    return file_version


@app.post(
    "/api/files/{file_pk}/versions/{version_pk}/restore/",
    response_model=file_schemas.File,
)
def restore_file_version(
        file_pk: UUID,
        version_pk: str,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    db_file = file_version_service.restore_file_version(db=db, file_pk=file_pk,
                                                        version_pk=version_pk,
                                                        user=user)
    if db_file is None:
        raise HTTPException(status_code=404, detail="File not found")
    return db_file


@app.get("/api/files/{file_pk}/versions/{version_pk}/preview/",
         response_model=file_schemas.FilePreviewVersion)
def preview_file_version(
        file_pk: UUID,
        version_pk: UUID,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    # logger.info(user)
    version_metadata = file_version_service.get_file_version_metadata \
        (db=db,
         file_pk=file_pk,
         version_pk=version_pk,
         user=user)

    if version_metadata is None:
        raise HTTPException(status_code=404, detail="File not found")
    return version_metadata


@app.get("/api/files/{file_pk}/relations/",
         response_model=list[relation_schemas.Relation])
def get_file_relations(
    request: Request,
    file_pk: UUID,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return file_service.get_file_relations(
        db=db, file_pk=file_pk, params=request.query_params._dict, user=user
    )


@app.delete(
    "/api/files/{file_pk}/relations/{relation_pk}/",
    response_model=simple_messege_response,
)
def delete_file_relation(
    file_pk: UUID,
    relation_pk: UUID,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    file_service.delete_file_relation(
        db=db, file_pk=file_pk, relation_pk=relation_pk, user=user
    )
    return "ok"


@app.post("/api/comments/", response_model=simple_messege_response)
def create_comment(
        comment: comment_schemas.CreateComment,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    db_comment = comment_service.create_comment(db=db, comment=comment,
                                                user=user)
    if db_comment is None:
        raise HTTPException(status_code=404, detail="Comment not found")
    return "ok"


@app.post("/api/users/me/tokens", response_model=UserTokenCreated, status_code=201)
def create_user_token(
    body: UserTokenCreate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if user.admin:
        raise HTTPException(
            status_code=403, detail="Admin users cannot create personal access tokens"
        )
    db_token, token = user_service.create_user_token(
        db, user.id, body.name, body.validity_days
    )
    return UserTokenCreated(
        id=db_token.id,
        name=db_token.name,
        created_at=db_token.created_at,
        expires_at=db_token.expires_at,
        access_token=token,
    )


@app.get("/api/users/me/tokens", response_model=list[UserTokenInfo])
def list_user_tokens(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return user_service.list_user_tokens(db, user.id)


@app.delete("/api/users/me/tokens/{token_id}", status_code=204)
def revoke_user_token(
    token_id: UUID,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if not user_service.revoke_user_token(db, user.id, token_id):
        raise HTTPException(status_code=404, detail="Token not found")
    return Response(status_code=204)


@app.get('/api/users/me', response_model=User)
async def user_me(user: User = Depends(get_current_user)):
    return user


@app.put("/api/change_password", response_model=simple_messege_response)
def change_password(
    password: PasswordChange,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    db_user = gui_password_change(db=db, user=user, none_hashed_password=password)
    if db_user is None:
        raise HTTPException(status_code=404, detail="User not found")
    return "ok"


@app.get("/api/login-keycloak", response_class=RedirectResponse)
def keycloak_redirect():
    redirect_uri = f"{URL_BASE_PATH}callback"
    state = secrets.token_urlsafe(32)
    auth_url =  keycloak_openid.auth_url(
            redirect_uri=redirect_uri,
            scope="openid profile email",
            state=state,
    )
    response = RedirectResponse(url=auth_url)
    state_cookie = jwt.encode(
        {"oauth_state": state,
         "exp": datetime.datetime.now(datetime.timezone.utc) + timedelta(minutes=5)},
        JWT_SECRET_KEY, algorithm=JWT_ALGORITHM,
    )
    response.set_cookie(
        "keycloak_state", state_cookie, max_age=300,
        path=urlsplit(redirect_uri).path,
        secure=urlsplit(redirect_uri).scheme == "https",
        httponly=True, samesite="lax",
    )
    return response


@app.get("/api/logout-keycloak", response_class=RedirectResponse)
def keycloak_logout():
    logout_url = keycloak_openid.well_known()['end_session_endpoint']
    redirect_url = f"{APP_BASE_PATH}login"
    params = {"post_logout_redirect_uri": redirect_url, "client_id": KEYCLOAK_CLIENT_ID}
    return RedirectResponse(url=f"{logout_url}?{urlencode(params)}")


@app.get("/api/callback", response_class=RedirectResponse)
def keycloak_callback(
    request: Request, code: str, state: str | None = None,
    db: Session = Depends(get_db),
):
    try:
        saved_state = jwt.decode(
            request.cookies.get("keycloak_state", ""), JWT_SECRET_KEY,
            algorithms=[JWT_ALGORITHM], options={"require": ["exp", "oauth_state"]},
        )["oauth_state"]
        if not state or not isinstance(saved_state, str) or not secrets.compare_digest(
            state.encode(), saved_state.encode()
        ):
            raise ValueError("State mismatch")
    except (jwt.exceptions.PyJWTError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid or expired login state")

    def login_redirect(url):
        response = RedirectResponse(url=url)
        response.delete_cookie(
            "keycloak_state", path=urlsplit(f"{URL_BASE_PATH}callback").path,
        )
        return response

    # fetch token
    token = keycloak_openid.token(
        grant_type='authorization_code',
        code=code,
        redirect_uri=f"{URL_BASE_PATH}callback"
    )
    if not token:
        return login_redirect(f"{APP_BASE_PATH}login")

    # introsepction
    userinfo = keycloak_openid.introspect(token['access_token'])
    if not userinfo:
        return login_redirect(f"{APP_BASE_PATH}login")

    # update user
    user = update_oidc_user(db=db, oidc_user=OIDCUserCreate.parse_obj(userinfo))
    if (user):
        update_oidc_user_groups(db=SessionLocal(), user=user)
        access_token_expires = timedelta(seconds=JWT_ACCESS_TOKEN_EXPIRE_SECONDS)
        access_token = create_access_token(
            data={"sub": user.username}, expires_delta=access_token_expires
            )
        # redirect to login page with token parameter
        params = {"token": access_token}
        return login_redirect(f"{APP_BASE_PATH}login?{urlencode(params)}")

    return login_redirect(f"{APP_BASE_PATH}login")


@app.post("/api/token")
async def login_for_access_token(
    username: Annotated[str, Form(max_length=AUTH_CRED_LIMIT)],
    password: Annotated[str, Form(max_length=AUTH_CRED_LIMIT)],
    db: Session = Depends(get_db),
) -> Token:
    user = authenticate_user(db=db, username=username.strip(),
                             password=password.strip())

    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    access_token_expires = timedelta(seconds=JWT_ACCESS_TOKEN_EXPIRE_SECONDS)
    # we align to keycloak's sub
    access_token = create_access_token(
        data={"sub": user.username}, expires_delta=access_token_expires
    )
    return Token(access_token=access_token, token_type="bearer")

@app.post("/api/refresh-token")
def refresh_access_token(access_token: Token, db: Session = Depends(get_db)) -> Token:
    try:
        username = verify_jwt_with_leeway(access_token, db=db)
        access_token_expires = timedelta(seconds=JWT_ACCESS_TOKEN_EXPIRE_SECONDS)
        new_token = create_access_token(
            data={"sub": username}, expires_delta=access_token_expires
        )
        return Token(access_token=new_token, token_type="bearer")
    except jwt.exceptions.PyJWTError as e:
        raise HTTPException(status_code=403) from e


@app.get("/api/transfer")
def get_transfer_token(
        user: User = Depends(get_current_user)) -> TokenWithDelta:
    if not user:
        raise HTTPException(status_code=403)
    # negative timedelta to reduce the leeway for refreshing
    # makes qrcode invalid after TOKEN_VALIDITY seconds
    access_token_expires = timedelta(
        seconds=max(10, min(JWT_LEEWAY, TOKEN_VALIDITY)) - JWT_LEEWAY)
    # we align to keycloak's sub
    access_token = create_access_token(
        data={"sub": user.username}, expires_delta=access_token_expires
    )
    return TokenWithDelta(access_token=access_token, token_type="bearer",
                          token_validity=TOKEN_VALIDITY)




@app.get("/api/search/", response_model=list[text_search.search_result_type])
def eln_search(
    model: str = Query(),
    search: str = Query(),
    db: Session = Depends(get_db),
    typesense_client=Depends(get_typesense_client),
    user: User = Depends(get_current_user),
):
    # logger.info(user)
    result = text_search.search_with_model(
        db=db, model=model, search_text=search, user=user, typesense=typesense_client
    )
    return result


@app.get("/api/admin/users", response_model=list[UserExtendedConnected])
def get_users(
    request: Request,
    ordering: OrderingParam = Query(None),
    limit: int = Query(None),
    offset: int = Query(None),
    search: str = Query(None),
    deleted: bool = Query(None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    db_users = admin_user_service.get_all_users(
        db=db, params=request.query_params._dict, user=user
    )
    if db_users is None:
        raise HTTPException(status_code=404, detail="Users not found")
    return db_users


@app.post("/api/admin/users", response_model=UserExtended)
def create_user(
        user_to_create: GuiUserCreate,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    db_user = guicreate_user(db=db, user=user,
                             user_to_create=user_to_create)
    if db_user is None:
        raise HTTPException(status_code=404, detail="User not found")
    return db_user


@app.get("/api/admin/users/{user_id}", response_model=UserWithPrivileges)
def get_user(
        user_id: int,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    db_user = admin_user_service.get_user_by_id(db=db, user=user,
                                                user_id=user_id)
    if db_user is None:
        raise HTTPException(status_code=404, detail="User not found")
    return db_user


@app.patch("/api/admin/users/{user_id}", response_model=UserExtended)
def patch_user(
        user_id: int,
        user_to_patch: GuiUserPatch,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    db_user = user_service.gui_patch_user(db=db,
                                          authed_user=user,
                                          user_id=user_id,
                                          user_to_patch=user_to_patch)
    if db_user is None:
        raise HTTPException(status_code=404, detail="User not found")
    return db_user


@app.patch("/api/admin/users/{user_id}/foo", response_model=UserExtended)
def patch_user_password(
        user_id: int,
        password_to_patch: PasswordPatch,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    db_user = gui_patch_user_password(db=db,
                                      authed_user=user,
                                      user_id=user_id,
                                      password_to_patch=password_to_patch)
    if db_user is None:
        raise HTTPException(status_code=404, detail="User not found")
    return db_user


@app.patch("/api/admin/users/{user_id}/soft_delete/", response_model=UserExtended)
def soft_delete_user(
        user_id: int,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    db_user = admin_user_service.soft_delete_user(db=db,
                                                  user_id=user_id,
                                                  user=user)
    if db_user is None:
        raise HTTPException(status_code=404, detail="User not found")
    return db_user


@app.patch("/api/admin/users/{user_id}/restore/", response_model=UserExtended)
def restore_user(
        user_id: int,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    db_user = admin_user_service.restore_user(db=db,
                                              user_id=user_id,
                                              user=user)
    if db_user is None:
        raise HTTPException(status_code=404, detail="User not found")
    return db_user


@app.get("/api/admin/admins", response_model=list[AdminExtended])
def get_admins(
    request: Request,
    ordering: OrderingParam = Query(None),
    limit: int = Query(None),
    offset: int = Query(None),
    search: str = Query(None),
    deleted: bool = Query(None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    db_users = admin_user_service.get_all_admins(
        db=db, params=request.query_params._dict, user=user
    )
    if db_users is None:
        raise HTTPException(status_code=404, detail="Admins not found")
    return db_users


@app.patch("/api/admin/admins/{user_id}/soft_delete/",
           response_model=AdminExtended)
def soft_delete_admin(
        user_id: int,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    db_user = admin_user_service.remove_as_admin(db=db,
                                                 user_id=user_id,
                                                 user=user)
    if db_user is None:
        raise HTTPException(status_code=404, detail="Admin not found")
    return db_user


@app.patch("/api/admin/admins/{user_id}/restore/", response_model=AdminExtended)
def restore_admin(
        user_id: int,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    db_user = admin_user_service.set_as_admin(db=db,
                                              user_id=user_id,
                                              user=user)
    if db_user is None:
        raise HTTPException(status_code=404, detail="Admin not found")
    return db_user


@app.get("/api/admin/groups",
         response_model=list[user_to_group_schema.ExtendedGroup])
def get_groups(
    request: Request,
    ordering: OrderingParam = Query(None),
    limit: int = Query(None),
    offset: int = Query(None),
    search: str = Query(None),
    deleted: bool = Query(None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    db_groups = user_to_group_service.get_all_groups(
        db=db, params=request.query_params._dict, user=user
    )
    if db_groups is None:
        raise HTTPException(status_code=404, detail="Group or user not found")
    return db_groups


@app.get("/api/admin/groups/{group_pk}", response_model=list[str])
def get_group(
        group_pk: UUID,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    title = user_to_group_service.get_groupname(db=db,
                                                group_pk=group_pk,
                                                user=user)
    if title is None:
        raise HTTPException(status_code=404, detail="Group or user not found")
    return [title]


@app.patch(
    "/api/admin/groups/{group_pk}/soft_delete/", response_model=simple_messege_response
)
def delete_group(
        group_pk: UUID,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    message = user_to_group_service.gui_delete_group(db=db,
                                                     authed_user=user,
                                                     group_pk=group_pk)
    if message is None:
        raise HTTPException(status_code=404, detail="Group not found")
    return message


@app.post("/api/admin/groups", response_model=user_to_group_schema.Group)
def create_group(
        group_to_create: user_to_group_schema.Group_Create,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    db_group = user_to_group_service.gui_create_group(db=db,
                                                      user=user,
                                                      group=group_to_create)
    if db_group is None:
        raise HTTPException(status_code=404, detail="Group or user not found")
    return db_group


@app.get("/api/admin/group/groupadmins/{group_pk}",
         response_model=list[GroupUserExtended])
def get_group_groupadmins(
    request: Request,
    group_pk: UUID,
    ordering: OrderingParam = Query(None),
    limit: int = Query(None),
    offset: int = Query(None),
    search: str = Query(None),
    deleted: bool = Query(None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    db_groups = user_to_group_service.get_all_groupadmins(
        db=db, group_pk=group_pk, params=request.query_params._dict, authed_user=user
    )
    if db_groups is None:
        raise HTTPException(status_code=404, detail="Group or user not found")
    return db_groups


@app.patch(
    "/api/admin/group/groupadmins/{group_pk}/{user_id}/soft_delete/",
    response_model=simple_messege_response,
)
def soft_delete_groupadmin(
        user_id: int,
        group_pk: UUID,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    db_user_to_group = user_to_group_service.gui_remove_as_groupadmin_from_group(
        db=db,
        group_pk=group_pk,
        user_id=user_id,
        authed_user=user)
    if db_user_to_group == 0:
        raise HTTPException(status_code=204)
    if db_user_to_group is None:
        raise HTTPException(status_code=404, detail="Group or user not found")
    return "ok"


@app.patch(
    "/api/admin/group/groupadmins/{group_pk}/{user_id}/restore/",
    response_model=simple_messege_response,
)
def restore_groupadmin(
        user_id: int,
        group_pk: UUID,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    db_user_to_group = user_to_group_service.gui_add_as_groupadmin_to_group(
        db=db,
        group_pk=group_pk,
        user_id=user_id,
        authed_user=user)
    if db_user_to_group is None:
        raise HTTPException(status_code=404, detail="Group or user not found")
    return "ok"


@app.get(
    "/api/admin/group/groupusers/{group_pk}", response_model=list[GroupUserExtended]
)
def get_group_users(
    request: Request,
    group_pk: UUID,
    ordering: OrderingParam = Query(None),
    limit: int = Query(None),
    offset: int = Query(None),
    search: str = Query(None),
    deleted: bool = Query(None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    db_groups = user_to_group_service.get_all_groupusers(
        db=db, group_pk=group_pk, params=request.query_params._dict, authed_user=user
    )
    if db_groups is None:
        raise HTTPException(status_code=404, detail="Group or user not found")
    return db_groups


@app.patch(
    "/api/admin/group/groupusers/{group_pk}/{user_id}/soft_delete/",
    response_model=simple_messege_response,
)
def soft_delete_group_user(
        user_id: int,
        group_pk: UUID,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    db_user_to_group = user_to_group_service.gui_remove_as_user_from_group(
        db=db,
        group_pk=group_pk,
        user_id=user_id,
        authed_user=user)
    if db_user_to_group == 0:
        raise HTTPException(status_code=204)
    if db_user_to_group is None:
        raise HTTPException(status_code=404, detail="Group or user not found")
    return "ok"


@app.patch(
    "/api/admin/group/groupusers/{group_pk}/{user_id}/restore/",
    response_model=simple_messege_response,
)
def restore_group_user(
        user_id: int,
        group_pk: UUID,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    db_user_to_group = user_to_group_service.gui_add_as_user_to_group(db=db,
                                                                      group_pk=group_pk,
                                                                      user_id=user_id,
                                                                      authed_user=user)
    if db_user_to_group is None:
        raise HTTPException(status_code=404, detail="Group or user not found")
    return "ok"


@app.get(
    "/api/admin/group/groupguests/{group_pk}", response_model=list[GroupUserExtended]
)
def get_group_guests(
    request: Request,
    group_pk: UUID,
    ordering: OrderingParam = Query(None),
    limit: int = Query(None),
    offset: int = Query(None),
    search: str = Query(None),
    deleted: bool = Query(None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    db_groups = user_to_group_service.get_all_groupguests(
        db=db, group_pk=group_pk, params=request.query_params._dict, authed_user=user
    )
    if db_groups is None:
        raise HTTPException(status_code=404, detail="Group not found")
    return db_groups


@app.patch(
    "/api/admin/group/groupguests/{group_pk}/{user_id}/soft_delete/",
    response_model=simple_messege_response,
)
def soft_delete_group_guest(
        user_id: int,
        group_pk: UUID,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    db_user_to_group = user_to_group_service.gui_remove_as_guest_from_group(
        db=db,
        group_pk=group_pk,
        user_id=user_id,
        authed_user=user)
    if db_user_to_group == 0:
        raise HTTPException(status_code=204)
    if db_user_to_group is None:
        raise HTTPException(status_code=404, detail="Group not found")
    return "ok"


@app.patch(
    "/api/admin/group/groupguests/{group_pk}/{user_id}/restore/",
    response_model=simple_messege_response,
)
def add_group_guests(
        user_id: int,
        group_pk: UUID,
        db: Session = Depends(get_db),
        user: User = Depends(get_current_user)):
    db_user_to_group = user_to_group_service.gui_add_as_guest_to_group(db=db,
                                                                       group_pk=group_pk,
                                                                       user_id=user_id,
                                                                       authed_user=user)
    if db_user_to_group is None:
        raise HTTPException(status_code=404, detail="Group not found")
    return "ok"
