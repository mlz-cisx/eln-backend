import base64
import datetime
import io
import json
import os
import pathlib
import sys
from copy import deepcopy

from PIL import Image
from fastapi.exceptions import HTTPException
from fastapi.responses import FileResponse
from sqlalchemy import or_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, defer
from sqlalchemy.sql import text
from typesense import Client
from typesense.exceptions import TypesenseClientError

import joeseln_backend.conf.base_conf as base_conf
from joeseln_backend.auth import security
from joeseln_backend.auth.security import get_user_from_jwt
from joeseln_backend.conf.base_conf import (
    LABBOOK_QUERY_MODE,
    URL_BASE_PATH,
)
from joeseln_backend.conf.content_types import picture_content_type
from joeseln_backend.full_text_search.typesense_service import (
    update_delete_status_typesense,
)
from joeseln_backend.helper import db_ordering
from joeseln_backend.helper.upload_limits import decompress_upload
from joeseln_backend.helper.restore_with_row import shift_elements_after_restore
from joeseln_backend.models import models
from joeseln_backend.mylogging.root_logger import logger
from joeseln_backend.services.comment.comment_schemas import Comment
from joeseln_backend.services.entry_path.entry_path_service import (
    create_entry,
    create_path,
)
from joeseln_backend.services.history.history_service import \
    create_history_entry
from joeseln_backend.services.labbook.labbook_service import (
    check_for_labbook_access,
    check_for_labbook_admin_access,
    get_all_labbook_ids_from_non_admin_user,
)
from joeseln_backend.services.labbookchildelements.labbookchildelement_schemas import \
    Toggle_Hidden_Delete
from joeseln_backend.services.picture.picture_schemas import (
    PictureUpload,
    UpdatePictureTitle,
)
from joeseln_backend.services.privileges.admin_privileges.privileges_service import (
    ADMIN,
)
from joeseln_backend.services.privileges.privileges_service import (
    create_pic_privileges,
    create_strict_privileges,
)
from joeseln_backend.services.user_to_group.user_to_group_service import (
    check_for_admin_role_with_user_id,
    check_for_guest_role,
    get_user_group_roles,
    get_user_group_roles_with_match,
)
from joeseln_backend.ws.events import transmit


def get_all_pictures(db: Session, params, user):
    # print(params.get('ordering'))
    order_params = db_ordering.get_order_params(ordering=params.get("ordering"))
    labbook_id = params.get("labbook_id")
    hidden_deleted = params.get("hidden_deleted")
    additional_filters = []
    if labbook_id is not None:
        additional_filters.append(models.Labbookchildelement.labbook_id == labbook_id)

    if hidden_deleted is not None:
        additional_filters.append(models.Picture.hidden_deleted == False)

    if user.admin:
        if params.get("search"):
            search_text = params.get("search")
            pics = (
                db.query(models.Picture)
                .options(defer(models.Picture.canvas_content))
                .filter_by(deleted=bool(params.get("deleted")))
                .join(
                    models.Labbookchildelement,
                    models.Picture.elem_id == models.Labbookchildelement.id,
                )
                .join(
                    models.Labbook,
                    models.Labbook.id == models.Labbookchildelement.labbook_id,
                )
                .filter(
                    *additional_filters,
                    or_(
                        models.Labbook.title.ilike(f"%{search_text}%"),
                        models.Picture.title.ilike(f"%{search_text}%"),
                    ),
                    models.Labbook.deleted == False,
                )
                .order_by(text("picture." + order_params))
                .offset(params.get("offset"))
                .limit(params.get("limit"))
                .all()
            )
        else:
            pics = (
                db.query(models.Picture)
                .options(defer(models.Picture.canvas_content))
                .filter_by(deleted=bool(params.get("deleted")))
                .join(
                    models.Labbookchildelement,
                    models.Picture.elem_id == models.Labbookchildelement.id,
                )
                .join(
                    models.Labbook,
                    models.Labbook.id == models.Labbookchildelement.labbook_id,
                )
                .filter(*additional_filters, models.Labbook.deleted == False)
                .order_by(text("picture." + order_params))
                .offset(params.get("offset"))
                .limit(params.get("limit"))
                .all()
            )
        for pic in pics:
            db_user_created = db.get(models.User, pic.created_by_id)
            db_user_modified = db.get(models.User, 
                pic.last_modified_by_id)
            pic.created_by = db_user_created
            pic.last_modified_by = db_user_modified

            try:
                lb_elem = db.get(models.Labbookchildelement, pic.elem_id)
                lb = db.get(models.Labbook, lb_elem.labbook_id)
                pic.lb_title = lb.title
            except SQLAlchemyError:
                pic.lb_title = 'None'

        return pics

    labbook_ids = get_all_labbook_ids_from_non_admin_user(db=db, user=user)
    additional_filters.append(models.Labbookchildelement.labbook_id.in_(labbook_ids))

    if params.get("search"):
        search_text = params.get("search")
        pics = (
            db.query(models.Picture)
            .options(defer(models.Picture.canvas_content))
            .filter_by(deleted=bool(params.get("deleted")))
            .join(
                models.Labbookchildelement,
                models.Picture.elem_id == models.Labbookchildelement.id,
            )
            .filter(*additional_filters)
            .join(
                models.Labbook,
                models.Labbook.id == models.Labbookchildelement.labbook_id,
            )
            .filter(
                or_(
                    models.Labbook.title.ilike(f"%{search_text}%"),
                    models.Picture.title.ilike(f"%{search_text}%"),
                ),
                models.Labbook.deleted == False,
            )
            .order_by(text("picture." + order_params))
            .offset(params.get("offset"))
            .limit(params.get("limit"))
            .all()
        )
    else:
        pics = (
            db.query(models.Picture)
            .options(defer(models.Picture.canvas_content))
            .filter_by(deleted=bool(params.get("deleted")))
            .join(
                models.Labbookchildelement,
                models.Picture.elem_id == models.Labbookchildelement.id,
            )
            .join(
                models.Labbook,
                models.Labbook.id == models.Labbookchildelement.labbook_id,
            )
            .filter(*additional_filters, models.Labbook.deleted == False)
            .order_by(text("picture." + order_params))
            .offset(params.get("offset"))
            .limit(params.get("limit"))
            .all()
        )

    for pic in pics:
        db_user_created = db.get(models.User, pic.created_by_id)
        db_user_modified = db.get(models.User, 
            pic.last_modified_by_id)
        pic.created_by = db_user_created
        pic.last_modified_by = db_user_modified

        try:
            lb_elem = db.get(models.Labbookchildelement, pic.elem_id)
            lb = db.get(models.Labbook, lb_elem.labbook_id)
            pic.lb_title = lb.title
        except SQLAlchemyError:
            pic.lb_title = 'None'

    return pics


def get_picture(db: Session, picture_pk, user):
    db_picture = db.get(models.Picture, picture_pk)
    db_user_created = db.get(models.User, db_picture.created_by_id)
    db_user_modified = db.get(models.User, db_picture.last_modified_by_id)
    db_picture.created_by = db_user_created
    db_picture.last_modified_by = db_user_modified

    pic = build_download_url_with_token(
        picture=deepcopy(db_picture), user=user)

    return pic


def get_canvas_content(db: Session, picture_pk, user):
    db_picture = db.get(models.Picture, picture_pk)
    if db_picture:
        lb_elem = db.get(models.Labbookchildelement, db_picture.elem_id)
        if not lb_elem:
            return None
        if user.admin:
            return db_picture
        if not check_for_labbook_access(db=db, labbook_pk=lb_elem.labbook_id,
                                        user=user):
            raise HTTPException(status_code=403, detail="Labbook access denied")
        return db_picture
    return None


def update_title(db: Session, tsClient: Client, picture_pk, user,
                 pic_payload: UpdatePictureTitle):
    db_picture = db.get(models.Picture, picture_pk)
    if db_picture is None:
        raise HTTPException(status_code=404, detail="Picture not found")

    old_title = db_picture.title

    db_picture.title = pic_payload.title
    db_picture.last_modified_at = datetime.datetime.now()
    db_picture.last_modified_by_id = user.id

    lb_elem = db.get(models.Labbookchildelement, db_picture.elem_id)

    lb_to_update = db.get(models.Labbook, lb_elem.labbook_id)
    lb_to_update.last_modified_at = datetime.datetime.now()
    lb_to_update.last_modified_by_id = user.id

    db_user_created = db.get(models.User, db_picture.created_by_id)

    # picture created by instrument
    if db_user_created.admin and check_for_labbook_admin_access(db=db,
                                                                labbook_pk=lb_elem.labbook_id,
                                                                user=user):
        try:
            db.commit()
        except SQLAlchemyError as e:
            logger.error(e)
            db.close()
            return
        db.refresh(db_picture)
        db_user_created = db.get(models.User, db_picture.created_by_id)
        db_picture.created_by = db_user_created
        db_picture.last_modified_by = user
        db.close()
        transmit({'model_name': 'picture_title', 'model_pk': str(picture_pk)})
        pic = build_download_url_with_token(
            picture=deepcopy(db_picture), user=user)

        changerecords = [['title', old_title, pic_payload.title]]
        # changeset_types:
        # U : edited/updated, R : restored, S: trashed , I initialized/created
        create_history_entry(db=db,
                             elem_id=picture_pk,
                             user=user,
                             object_type_id=40,
                             changeset_type='U',
                             changerecords=changerecords)

        update_pic_typesense(pic, pic.canvas_content, tsClient)

        return pic

    # picture not created by an admin
    if not db_user_created.admin and check_for_labbook_access(db=db,
                                                              labbook_pk=lb_elem.labbook_id,
                                                              user=user):

        try:
            db.commit()
        except SQLAlchemyError as e:
            logger.error(e)
            db.close()
            return

        db.refresh(db_picture)
        db_user_created = db.get(models.User, db_picture.created_by_id)
        db_picture.created_by = db_user_created
        db_picture.last_modified_by = user
        db.close()
        transmit({'model_name': 'picture_title', 'model_pk': str(picture_pk)})
        pic = build_download_url_with_token(
            picture=deepcopy(db_picture), user=user)

        changerecords = [['title', old_title, pic_payload.title]]
        # changeset_types:
        # U : edited/updated, R : restored, S: trashed , I initialized/created
        create_history_entry(db=db,
                             elem_id=picture_pk,
                             user=user,
                             object_type_id=40,
                             changeset_type='U',
                             changerecords=changerecords)

        return pic

    raise HTTPException(status_code=403, detail="Edit access denied")


def update_canvas_content(
        db: Session,
        tsClient: Client,
        picture_pk,
        user,
        pic_payload: PictureUpload):
    canvas_content = pic_payload.canvas_content or ""

    if len(canvas_content.encode("utf-8")) > (
            base_conf.ELEM_MAXIMUM_SIZE << 10):
        raise HTTPException(status_code=413, detail="Content exceeded")

    db_picture = db.get(models.Picture, picture_pk)
    if db_picture is None:
        raise HTTPException(status_code=404, detail="Picture not found")
    db_picture.canvas_content = canvas_content
    db_picture.last_modified_at = datetime.datetime.now()
    db_picture.last_modified_by_id = user.id

    lb_elem = db.get(models.Labbookchildelement, db_picture.elem_id)

    lb_to_update = db.get(models.Labbook, lb_elem.labbook_id)
    lb_to_update.last_modified_at = datetime.datetime.now()
    lb_to_update.last_modified_by_id = user.id

    if not user.admin and lb_to_update.strict_mode \
            and user.id != db_picture.created_by_id:
        raise HTTPException(status_code=403, detail="Edit access denied")

    # picture can be edited by every user if not in strict mode
    if check_for_labbook_access(
            db=db,
            labbook_pk=lb_elem.labbook_id,
            user=user):

        try:
            db.commit()
        except SQLAlchemyError as e:
            logger.error(e)
            db.close()
            return None

        # store texts into typesense for searching
        try:
            objects = json.loads(canvas_content).get('objects', [])
            texts = ' '.join(
                obj.get('text', '')
                for obj in objects
                if 'text' in obj
            )
            update_pic_typesense(db_picture, texts, tsClient)
        except (json.JSONDecodeError, TypeError) as e:
            logger.error(e)

        db.refresh(db_picture)
        db_user_created = db.get(models.User, db_picture.created_by_id)
        db_picture.created_by = db_user_created
        db_picture.last_modified_by = user

        db.close()

        transmit({
            'model_name': 'picture_content',
            'origin': pic_payload.origin,
            'model_pk': str(picture_pk),
        })

        pic = build_download_url_with_token(
            picture=deepcopy(db_picture),
            user=user,
        )

        changerecords = [['canvas_content', '...', '...']]

        # changeset_types:
        # U : edited/updated, R : restored, S: trashed, I : initialized/created
        create_history_entry(
            db=db,
            elem_id=picture_pk,
            user=user,
            object_type_id=40,
            changeset_type='U',
            changerecords=changerecords,
        )

        return pic

    raise HTTPException(status_code=403, detail="Edit access denied")


def get_all_deleted_pics(db: Session):
    pics = db.query(models.Picture).filter_by(
        deleted=True).order_by(text('title asc')).all()
    return pics


def get_picture_with_privileges(db: Session, picture_pk, user, If_None_Match):
    db_picture = db.get(models.Picture, picture_pk)
    if db_picture:
        etag = f'{db_picture.id}-{db_picture.last_modified_at}'
        if If_None_Match == etag:
            raise HTTPException(status_code=304) 

        db_user_created = db.get(models.User, db_picture.created_by_id)
        db_user_modified = db.get(models.User, 
            db_picture.last_modified_by_id)
        db_picture.created_by = db_user_created
        db_picture.last_modified_by = db_user_modified

        pic = build_download_url_with_token(
            picture=deepcopy(db_picture), user=user)

        lb_elem = db.get(models.Labbookchildelement, db_picture.elem_id)

        if not lb_elem:
            return None

        pic.position_y = lb_elem.position_y
        pic.labbook_id = lb_elem.labbook_id

        if user.admin:
            return {'content': {'privileges': ADMIN,
                                'picture': pic},
                    'etag': etag}

        lb_elem = db.get(models.Labbookchildelement, db_picture.elem_id)

        if not lb_elem:
            return None

        if not check_for_labbook_access(db=db, labbook_pk=lb_elem.labbook_id,
                                        user=user):
            raise HTTPException(status_code=403, detail="Labbook access denied")

        db_lb = db.get(models.Labbook, lb_elem.labbook_id)
        db_pic_creator = db.get(models.User, db_picture.created_by_id)

        picture_created_by = 'USER'
        if db_pic_creator.admin:
            picture_created_by = 'ADMIN'

        if db_lb and not db_lb.strict_mode:
            if LABBOOK_QUERY_MODE == 'match':
                user_roles = get_user_group_roles_with_match(db=db,
                                                             username=user.username,
                                                             groupname=db_lb.title)
                privileges = create_pic_privileges(
                    created_by=picture_created_by,
                    user_roles=user_roles)

            else:
                user_roles = get_user_group_roles(
                    db=db, username=user.username, groupname=db_lb.owner_group
                )
                privileges = create_pic_privileges(
                    created_by=picture_created_by,
                    user_roles=user_roles)

            return {'content':{'privileges': privileges, 'picture': pic}, 'etag': etag} 
        if db_lb and db_lb.strict_mode and user.id == db_pic_creator.id:
            privileges = create_strict_privileges(
                created_by='SELF')
            return {'content':{'privileges': privileges, 'picture': pic}, 'etag': etag}

        if db_lb and db_lb.strict_mode and user.id != db_pic_creator.id:
            privileges = create_strict_privileges(
                created_by='ANOTHER')
            return {'content':{'privileges': privileges, 'picture': pic}, 'etag': etag}
        return None
    return None


def get_picture_relations(db: Session, picture_pk, params, user):
    db_picture = db.get(models.Picture, picture_pk)
    lb_elem = db.get(models.Labbookchildelement, db_picture.elem_id)
    if check_for_labbook_access(db=db, labbook_pk=lb_elem.labbook_id,
                                user=user):

        if not params:
            relations = db.query(models.Relation).filter_by(
                right_object_id=picture_pk, deleted=False).order_by(
                models.Relation.created_at).all()
        else:
            order_params = db_ordering.get_order_params(
                ordering=params.get('ordering'))

            relations = db.query(models.Relation).filter_by(
                right_object_id=picture_pk, deleted=False).order_by(
                text(order_params)).offset(params.get('offset')).limit(
                params.get('limit')).all()

        for rel in relations:
            if rel.left_content_type == 70:
                db_comment = db.get(models.Comment, rel.left_object_id)

                db_user_created = db.get(models.User, 
                    db_comment.created_by_id)
                db_user_modified = db.get(models.User, 
                    db_comment.last_modified_by_id)
                rel.created_by = db_user_created
                rel.last_modified_by = db_user_modified
                db_comment.created_by = db_user_created
                db_comment.last_modified_by = db_user_modified
                rel.left_content_object = Comment.parse_obj(db_comment)
            else:
                rel.left_content_object = None

            db_user_created = db.get(models.User, 
                db_picture.created_by_id)
            db_user_modified = db.get(models.User, 
                db_picture.last_modified_by_id)
            db_picture.created_by = db_user_created
            db_picture.last_modified_by = db_user_modified
            rel.right_content_object = db_picture

        return relations

    return []


def delete_picture_relation(db: Session, picture_pk, relation_pk, user):
    db_pic = db.get(models.Picture, picture_pk)
    lb_elem = db.get(models.Labbookchildelement, db_pic.elem_id)
    db_relation = db.get(models.Relation, relation_pk)
    # comment can only be deteled by its creator or groupadmins
    if (
        db_relation
        and db_relation.right_object_id == picture_pk
        and db_relation.right_content_type == picture_content_type
        and lb_elem
        and (
            db_relation.created_by_id == user.id
            or check_for_labbook_admin_access(
                db=db, labbook_pk=lb_elem.labbook_id, user=user
            )
        )
    ):
        db_relation.deleted = True
        try:
            db.commit()
        except SQLAlchemyError as e:
            logger.error(e)
            db.close()
            return
        db.refresh(db_relation)

        comments_count = db.query(models.Relation).filter(
            models.Relation.right_object_id == picture_pk,
            models.Relation.deleted == False).count()

        transmit({'model_name': 'comments', 'model_pk': str(picture_pk),
                  'comments_count': comments_count})

        return True
    return None


def get_picture_related_comments_count(db: Session, picture_pk, user):
    relations_count = db.query(models.Relation).filter_by(
        right_object_id=picture_pk, deleted=False, left_content_type=70).count()

    return relations_count


def get_picture_for_export(db: Session, picture_pk):
    db_picture = db.get(models.Picture, picture_pk)
    db_user_created = db.get(models.User, db_picture.created_by_id)
    db_user_modified = db.get(models.User, db_picture.last_modified_by_id)
    db_picture.created_by = db_user_created
    db_picture.last_modified_by = db_user_modified
    elem = db.get(models.Labbookchildelement, db_picture.elem_id)
    db_picture.canvas_width = \
        round(84 * elem.width * 0.9)  # 84px default width per col
    db_picture.canvas_height = \
        round(36 * elem.height * 0.8)  # 36px default height per row
    return db_picture


def get_picture_filename(db: Session, picture_pk):
    pic = db.get(models.Picture, picture_pk)
    return pic.title




def get_picture_for_zip_export(db: Session, picture_pk):
    db_picture = db.get(models.Picture, picture_pk)
    db_user_created = db.get(models.User, db_picture.created_by_id)
    db_user_modified = db.get(models.User, db_picture.last_modified_by_id)
    db_picture.created_by = db_user_created
    db_picture.last_modified_by = db_user_modified
    db_picture.background_image = os.path.join(base_conf.PICTURES_BASE_PATH,
                                               db_picture.background_image)

    return db_picture


def get_lb_pk_from_picture(db: Session, picture_pk):
    pic = db.get(models.Picture, picture_pk)
    if pic is None or pic.elem_id is None:
        return None
    elem = db.get(models.Labbookchildelement, pic.elem_id)
    if elem is None:
        return None
    return elem.labbook_id


def create_picture(db: Session, title: str, display: str,
                   user, size: int = 0, canvas_content: str = None):
    if sys.getsizeof(title) > base_conf.ELEM_MAXIMUM_SIZE << 10:
        raise HTTPException(status_code=413, detail="Picture title exceeded")

    canvas_content = '{"version":"6.9.0","objects":[],"background":"#F8F8FF"}' \
        if canvas_content is None else canvas_content
    if size > base_conf.ELEM_MAXIMUM_SIZE << 10 or sys.getsizeof(
            canvas_content) > base_conf.ELEM_MAXIMUM_SIZE << 10:
        raise HTTPException(status_code=413, detail="Picture content exceeded")

    bi_file_path = f'{create_path(db=db)}'

    upload_entry_id = create_entry(db=db)
    db_picture = models.Picture(version_number=0,
                                uploaded_picture_entry_id=upload_entry_id,
                                title=title,
                                display=display,
                                background_image=bi_file_path,
                                canvas_content=canvas_content,
                                created_at=datetime.datetime.now(),
                                created_by_id=user.id,
                                last_modified_at=datetime.datetime.now(),
                                last_modified_by_id=user.id)

    db.add(db_picture)
    try:
        db.commit()
    except SQLAlchemyError as e:
        logger.error(e)
        db.close()
        return db_picture
    db.refresh(db_picture)

    # changerecord = [field_name,old_value,new_value]
    # changerecords = [changerecord, changerecord, .....]
    changerecords = [['title', None, title],
                     ['display', None, display]]
    # changeset_types:
    # U : edited/updated, R : restored, S: trashed , I initialized/created
    create_history_entry(db=db,
                         elem_id=db_picture.id,
                         user=user,
                         object_type_id=40,
                         changeset_type='I',
                         changerecords=changerecords)

    return db_picture


def clone_picture(db, bi_img_contents, info, user):
    if not user.admin:
        return
    info = json.loads(info)
    db_picture = create_picture(db=db,
                                title=info['title'],
                                display=info['display'],
                                canvas_content=info['canvas_content'],
                                user=user)

    if not db_picture:
        return None

    bi_img_path = os.path.join(base_conf.PICTURES_BASE_PATH,
                               db_picture.background_image)

    with open(bi_img_path, 'wb') as image:
        if bi_img_contents:
            image.write(bi_img_contents)
            image.close()
        else:
            pass

    pic = build_download_url_with_token(
        picture=deepcopy(db_picture), user=user)

    pic.created_by = user
    pic.last_modified_by = user

    return pic


def process_picture_upload_form(form, db, tsClient: Client, contents, user):
    if "labbook_pk" not in form:
        raise HTTPException(status_code=400, detail="Missing labbook_pk")

    if check_for_labbook_access(db=db, labbook_pk=form['labbook_pk'],
                                user=user) != 'Write':
        raise HTTPException(status_code=403)

    db_picture = create_picture(db=db, title=form['title'],
                                display=form['background_image'].filename,
                                size=form['background_image'].size, user=user)

    if not db_picture:
        return None

    bi_img_path = os.path.join(base_conf.PICTURES_BASE_PATH,
                               db_picture.background_image)

    base64_string = base64.b64encode(contents).decode("utf-8")

    with open(bi_img_path, 'wb') as image:
        image.write(contents)
        image.close()

    deepcopied_pic = deepcopy(db_picture)
    pic_to_update = db.get(models.Picture, deepcopied_pic.id)
    pic_to_update.canvas_content = get_canvas_content_with_imgbase64(
        img_src=base64_string)
    try:
        db.commit()
    except SQLAlchemyError as e:
        logger.error(e)
        db.close()
        return

    pic = build_download_url_with_token(
        picture=deepcopied_pic, user=user)

    pic.created_by = user
    pic.last_modified_by = user

    update_pic_typesense(pic, pic.canvas_content, tsClient)

    return pic


async def process_sketch_upload_form(form, db, tsClient: Client, user):
    if "labbook_pk" not in form:
        raise HTTPException(status_code=400, detail="Missing labbook_pk")

    if check_for_labbook_access(db=db, labbook_pk=form['labbook_pk'],
                                user=user) != 'Write':
        raise HTTPException(status_code=403)

    content = None
    canvas_content = form.get("canvas_content")
    if canvas_content:
        info_bytes = await canvas_content.read()
        content = decompress_upload(info_bytes)

    db_picture = create_picture(db=db, title=form['title'],
                                display=form['title'],
                                user=user, canvas_content=content)

    if db_picture is None:
        raise HTTPException(status_code=500, detail="Picture creation failed")

    bi_img_path = os.path.join(base_conf.PICTURES_BASE_PATH,
                               db_picture.background_image)

    with open(bi_img_path, 'wb'):
        pass  # do nothing, file is created empty

    pic = build_download_url_with_token(
        picture=deepcopy(db_picture), user=user)

    pic.created_by = user
    pic.last_modified_by = user

    update_pic_typesense(pic, pic.canvas_content, tsClient)

    return pic


def update_pic_typesense(pic: models.Picture, content: str, typesense: Client):
    try:
        document = {
                'subject': pic.title, 
                'content': content, 
                'last_modified_at': int(pic.last_modified_at.timestamp())}
        typesense.collections['pictures'].documents[str(pic.id)].update(document)
    except TypesenseClientError as e:
        logger.error(e)


def build_download_url_with_token(picture, user):
    access_token = security.build_download_token(user, picture.id)
    picture.background_image = f'{URL_BASE_PATH}pictures/{picture.id}/bi_download/?jwt={security.Token(access_token=access_token, token_type="bearer").access_token}'

    return picture


def build_bi_download_response(picture_pk, db, jwt):
    user = get_user_from_jwt(db=db, token=jwt, resource_uuid=picture_pk)
    if user is None:
        return
    db_picture = db.get(models.Picture, picture_pk)
    bi_img_path = os.path.join(base_conf.PICTURES_BASE_PATH,
                               db_picture.background_image)
    value = FileResponse(bi_img_path)

    return value





def get_picture_export_link(db: Session, picture_pk, user):
    db_picture = db.get(models.Picture, picture_pk)
    if db_picture is None:
        return None
    db_picture = build_picture_download_url_with_token(
        picture_to_process=db_picture,
        user=user)
    lb_elem = db.get(models.Labbookchildelement, db_picture.elem_id)

    export_link = {
        'url': db_picture.path,
        'filename': f'{db_picture.title}.pdf'
    }

    if user.admin or check_for_labbook_access(
            db=db, labbook_pk=lb_elem.labbook_id,
            user=user):
        return export_link

    return None


def build_picture_download_url_with_token(picture_to_process, user):
    access_token = security.build_download_token(user, picture_to_process.id)

    picture_to_process.path = f'{URL_BASE_PATH}pictures/{picture_to_process.id}/export?jwt={security.Token(access_token=access_token, token_type="bearer").access_token}'
    return picture_to_process


# needs to be heavily factorized
def soft_delete_picture(db: Session, tsClient: Client, picture_pk, labbook_data, user):
    pic_to_update = db.get(models.Picture, picture_pk)
    pic_to_update.deleted = True
    pic_to_update.last_modified_at = datetime.datetime.now()
    pic_to_update.last_modified_by_id = user.id

    lb_elem = db.get(models.Labbookchildelement, pic_to_update.elem_id)
    lb_elem.deleted = True
    lb_elem.last_modified_at = datetime.datetime.now()
    lb_elem.last_modified_by_id = user.id

    lb_to_update = db.get(models.Labbook, lb_elem.labbook_id)
    lb_to_update.last_modified_at = datetime.datetime.now()
    lb_to_update.last_modified_by_id = user.id

    # First possibility
    if user.admin:
        try:
            db.commit()
        except SQLAlchemyError as e:
            logger.error(e)
            db.close()
            return pic_to_update
        db.refresh(pic_to_update)

        db_user_created = db.get(models.User, pic_to_update.created_by_id)
        pic_to_update.created_by = db_user_created
        pic_to_update.last_modified_by = user
        try:
            transmit(
                {'model_name': 'labbook',
                 'model_pk': labbook_data.labbook_pk})
        except RuntimeError as e:
            logger.error(e)

        create_history_entry(db=db,
                             elem_id=picture_pk,
                             user=user,
                             object_type_id=40,
                             changeset_type='S',
                             changerecords=[])
        update_delete_status_typesense(pic_to_update, True, tsClient)
        return pic_to_update

    if not user.admin and lb_to_update.strict_mode \
            and user.id != pic_to_update.created_by_id:
        return None

    # Second possibility: it's a picture created by admin
    if check_for_admin_role_with_user_id(db=db,
                                         user_id=pic_to_update.created_by_id):

        # allowed only for groupadmins
        if check_for_labbook_admin_access(db=db, labbook_pk=lb_elem.labbook_id,
                                          user=user):
            try:
                db.commit()
            except SQLAlchemyError as e:
                logger.error(e)
                db.close()
                return pic_to_update
            db.refresh(pic_to_update)

            db_user_created = db.get(models.User, 
                pic_to_update.created_by_id)
            pic_to_update.created_by = db_user_created
            pic_to_update.last_modified_by = user
            try:
                transmit(
                    {'model_name': 'labbook',
                     'model_pk': labbook_data.labbook_pk})
            except RuntimeError as e:
                logger.error(e)

            create_history_entry(db=db,
                                 elem_id=picture_pk,
                                 user=user,
                                 object_type_id=40,
                                 changeset_type='S',
                                 changerecords=[])
            update_delete_status_typesense(pic_to_update, True, tsClient)
            return pic_to_update
        else:
            return None

    if check_for_guest_role(db=db, labbook_pk=lb_elem.labbook_id, user=user):
        return None

    # Third possibility: it's a note created by user
    labbook_ids = get_all_labbook_ids_from_non_admin_user(db=db, user=user)

    if lb_elem.labbook_id in labbook_ids:
        try:
            db.commit()
        except SQLAlchemyError as e:
            logger.error(e)
            db.close()
            return pic_to_update
        db.refresh(pic_to_update)

        db_user_created = db.get(models.User, 
            pic_to_update.created_by_id)
        pic_to_update.created_by = db_user_created
        pic_to_update.last_modified_by = user
        try:
            transmit(
                {'model_name': 'labbook',
                 'model_pk': labbook_data.labbook_pk})
        except RuntimeError as e:
            logger.error(e)

        create_history_entry(db=db,
                             elem_id=picture_pk,
                             user=user,
                             object_type_id=40,
                             changeset_type='S',
                             changerecords=[])

        update_delete_status_typesense(pic_to_update, True, tsClient)
        return pic_to_update

    return None


# needs to be heavily factorized
def hidden_delete_picture(db: Session, picture_pk,
                          hidden_delete: Toggle_Hidden_Delete, user):
    pic_to_update = db.query(models.Picture).get(picture_pk)
    if not pic_to_update:
        return None
    if pic_to_update.deleted == False:
        return None
    pic_to_update.hidden_deleted = hidden_delete.hidden_delete
    pic_to_update.last_modified_at = datetime.datetime.now()
    pic_to_update.last_modified_by_id = user.id
    lb_elem = db.query(models.Labbookchildelement).get(pic_to_update.elem_id)
    lb_to_update = db.query(models.Labbook).get(lb_elem.labbook_id)

    # First possibility
    if user.admin:
        try:
            db.commit()
        except SQLAlchemyError as e:
            logger.error(e)
            db.close()
            return pic_to_update
        db.refresh(pic_to_update)
        return pic_to_update

    if lb_to_update.strict_mode and user.id != pic_to_update.created_by_id:
        return None

    # Second possibility: it's a picture created by admin
    if check_for_admin_role_with_user_id(db=db,
                                         user_id=pic_to_update.created_by_id):

        # allowed only for groupadmins
        if check_for_labbook_admin_access(db=db, labbook_pk=lb_elem.labbook_id,
                                          user=user):
            try:
                db.commit()
            except SQLAlchemyError as e:
                logger.error(e)
                db.close()
                return pic_to_update
            db.refresh(pic_to_update)
            return pic_to_update
        else:
            return None

    if check_for_guest_role(db=db, labbook_pk=lb_elem.labbook_id, user=user):
        return None
    # Third possibility: it's a picture created by user
    labbook_ids = get_all_labbook_ids_from_non_admin_user(db=db, user=user)

    if lb_elem.labbook_id in labbook_ids:
        try:
            db.commit()
        except SQLAlchemyError as e:
            logger.error(e)
            db.close()
            return pic_to_update
        db.refresh(pic_to_update)
        return pic_to_update
    return None


def restore_picture(db: Session, tsClient: Client, picture_pk, user,
                    restored_row: int | None = None):
    pic_to_update = db.get(models.Picture, picture_pk)
    if pic_to_update is None:
        raise HTTPException(status_code=404, detail="Picture not found")
    pic_to_update.deleted = False
    pic_to_update.hidden_deleted = False
    pic_to_update.last_modified_at = datetime.datetime.now()
    pic_to_update.last_modified_by_id = user.id

    lb_elem = db.get(models.Labbookchildelement, pic_to_update.elem_id)
    # already restored
    if not lb_elem.deleted:
        return pic_to_update
    lb_elem.deleted = False
    lb_elem.last_modified_at = datetime.datetime.now()
    lb_elem.last_modified_by_id = user.id

    lb_to_update = db.get(models.Labbook, lb_elem.labbook_id)
    lb_to_update.last_modified_at = datetime.datetime.now()
    lb_to_update.last_modified_by_id = user.id

    # First possibility
    if user.admin:
        if restored_row is not None:
            position_below = shift_elements_after_restore(
                db=db,
                labbook_id=lb_elem.labbook_id,
                restored_row=restored_row,
                restored_height=lb_elem.height,
                restored_width=lb_elem.width,
                user=user
            )
            # finally place the restored element at the correct row
            lb_elem.position_y = position_below
            lb_elem.position_x = 0
        try:
            db.commit()
        except SQLAlchemyError as e:
            logger.error(e)
            db.close()
            return pic_to_update
        db.refresh(pic_to_update)

        db_user_created = db.get(models.User, pic_to_update.created_by_id)
        pic_to_update.created_by = db_user_created
        pic_to_update.last_modified_by = user

        query = db.query(models.Labbookchildelement).filter_by(
            labbook_id=lb_elem.labbook_id, deleted=False).all()

        if not query:
            try:
                transmit(
                    {'model_name': 'labbook',
                     'model_pk': lb_elem.labbook_id})
            except RuntimeError as e:
                logger.error(e)

        create_history_entry(db=db,
                             elem_id=picture_pk,
                             user=user,
                             object_type_id=40,
                             changeset_type='R',
                             changerecords=[])
        update_delete_status_typesense(pic_to_update, False, tsClient)
        transmit(
            {'model_name': 'labbook', 'model_pk': str(lb_elem.labbook_id)})
        return pic_to_update

    # Second possibility: it's a note created by admin
    if check_for_admin_role_with_user_id(db=db,
                                         user_id=pic_to_update.created_by_id):

        # allowed only for groupadmins
        if check_for_labbook_admin_access(db=db, labbook_pk=lb_elem.labbook_id,
                                          user=user):
            if restored_row is not None:
                position_below = shift_elements_after_restore(
                    db=db,
                    labbook_id=lb_elem.labbook_id,
                    restored_row=restored_row,
                    restored_height=lb_elem.height,
                    restored_width=lb_elem.width,
                    user=user
                )
                # finally place the restored element at the correct row
                lb_elem.position_y = position_below
                lb_elem.position_x = 0
            try:
                db.commit()
            except SQLAlchemyError as e:
                logger.error(e)
                db.close()
                return pic_to_update
            db.refresh(pic_to_update)

            db_user_created = db.get(models.User, 
                pic_to_update.created_by_id)
            pic_to_update.created_by = db_user_created
            pic_to_update.last_modified_by = user

            query = db.query(models.Labbookchildelement).filter_by(
                labbook_id=lb_elem.labbook_id, deleted=False).all()

            if not query:
                try:
                    transmit(
                        {'model_name': 'labbook',
                         'model_pk': lb_elem.labbook_id})
                except RuntimeError as e:
                    logger.error(e)
            create_history_entry(db=db,
                                 elem_id=picture_pk,
                                 user=user,
                                 object_type_id=40,
                                 changeset_type='R',
                                 changerecords=[])
            update_delete_status_typesense(pic_to_update, False, tsClient)
            transmit(
                {'model_name': 'labbook', 'model_pk': str(lb_elem.labbook_id)})
            return pic_to_update
        else:
            raise HTTPException(status_code=403, detail="Restore access denied")

    if check_for_guest_role(db=db, labbook_pk=lb_elem.labbook_id, user=user):
        raise HTTPException(status_code=403, detail="Restore access denied")
    # Third possibility: it's a note created by user
    labbook_ids = get_all_labbook_ids_from_non_admin_user(db=db, user=user)

    if lb_elem.labbook_id in labbook_ids:
        if restored_row is not None:
            position_below = shift_elements_after_restore(
                db=db,
                labbook_id=lb_elem.labbook_id,
                restored_row=restored_row,
                restored_height=lb_elem.height,
                restored_width=lb_elem.width,
                user=user
            )
            # finally place the restored element at the correct row
            lb_elem.position_y = position_below
            lb_elem.position_x = 0
        try:
            db.commit()
        except SQLAlchemyError as e:
            logger.error(e)
            db.close()
            return pic_to_update
        db.refresh(pic_to_update)

        db_user_created = db.get(models.User, 
            pic_to_update.created_by_id)
        pic_to_update.created_by = db_user_created
        pic_to_update.last_modified_by = user

        query = db.query(models.Labbookchildelement).filter_by(
            labbook_id=lb_elem.labbook_id, deleted=False).all()

        if not query:
            try:
                transmit(
                    {'model_name': 'labbook',
                     'model_pk': lb_elem.labbook_id})
            except RuntimeError as e:
                logger.error(e)

        create_history_entry(db=db,
                             elem_id=picture_pk,
                             user=user,
                             object_type_id=40,
                             changeset_type='R',
                             changerecords=[])
        update_delete_status_typesense(pic_to_update, False, tsClient)
        transmit(
            {'model_name': 'labbook', 'model_pk': str(lb_elem.labbook_id)})
        return pic_to_update

    raise HTTPException(status_code=403, detail="Restore access denied")


def remove_soft_deleted_picture(db: Session, picture_pk):
    pic_to_remove = db.get(models.Picture, picture_pk)

    bi_img_path = os.path.join(base_conf.PICTURES_BASE_PATH,
                               pic_to_remove.background_image)

    if pic_to_remove and pic_to_remove.deleted:
        lb_elem = db.get(models.Labbookchildelement, 
            pic_to_remove.elem_id)
        # only comment relations
        relations = db.query(models.Relation).filter_by(
            right_object_id=picture_pk, left_content_type=70).all()
        db.delete(pic_to_remove)
        # it has to be committed first because of foreign key dependency lb_elem
        try:
            db.commit()
        except SQLAlchemyError as e:
            print(e)
            db.close()
            return

        db.delete(lb_elem)
        for relation in relations:
            db.delete(relation)

        try:
            db.commit()
        except SQLAlchemyError as e:
            print(e)
            db.close()
            return
        try:
            file_to_rem = pathlib.Path(bi_img_path)
            file_to_rem.unlink()
        except FileNotFoundError as e:
            print(e)
            return
        return True
    return


def get_canvas_content_with_imgbase64(img_src: str, canvas_width=950,
                                      canvas_height=712):
    w, h = get_image_size_from_base64(img_src)

    if not w or not h:
        w, h = 200, 200  # safe fallback

    obj = {
        "version": "6.9.0",
        "objects": [
            {
                "type": "Image",
                "version": "6.9.1",
                "originX": "center",
                "originY": "center",
                "left": canvas_width / 2,
                "top": canvas_height / 2,
                "width": w,
                "height": h,
                "scaleX": 1,
                "scaleY": 1,
                "angle": 0,
                "src": f"data:image/png;base64,{img_src}",
                "crossOrigin": "anonymous",
                "filters": []
            }
        ],
        "background": "#F8F8FF"
    }

    return json.dumps(obj)


def get_image_size_from_base64(img_base64: str):
    try:
        if img_base64.startswith("data:image"):
            img_base64 = img_base64.split(",")[1]

        img_bytes = base64.b64decode(img_base64)
        img = Image.open(io.BytesIO(img_bytes))
        img.verify()
        img = Image.open(io.BytesIO(img_bytes))
        return img.width, img.height
    except Exception:
        return None, None
