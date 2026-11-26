import datetime
import json

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, defer

from joeseln_backend.conf.content_types import (
    file_content_type_model,
    note_content_type_model,
    picture_content_type_model,
    picture_content_type_version,
)
from joeseln_backend.models import models
from joeseln_backend.mylogging.root_logger import logger
from joeseln_backend.services.file import file_version_service
from joeseln_backend.services.labbook.labbook_service import (
    check_for_labbook_access,
    check_for_labbook_admin_access,
)
from joeseln_backend.services.note import note_version_service
from joeseln_backend.services.picture import picture_version_service


def get_all_labbook_versions(db: Session, labbook_pk, user, limit=None, offset=None):
    if not check_for_labbook_access(db=db, labbook_pk=labbook_pk, user=user):
        return None
    db_labbook = db.query(models.Labbook).get(labbook_pk)
    if db_labbook is None:
        return None
    db_labbook_versions = (
        db.query(models.Version)
        .options(defer(models.Version.version_metadata))
        .filter_by(object_id=labbook_pk)
        .order_by(models.Version.number.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    # renaming and json.dumps for schema
    for db_labbook_version in db_labbook_versions:
        db_user_created = db.get(models.User, 
            db_labbook_version.created_by_id)
        db_user_modified = db.get(models.User, 
            db_labbook_version.last_modified_by_id)
        db_labbook_version.created_by = db_user_created
        db_labbook_version.last_modified_by = db_user_modified

    return db_labbook_versions


def get_labbook_version_metadata(db: Session, labbook_pk, version_pk, user):
    if not check_for_labbook_admin_access(db=db, labbook_pk=labbook_pk,
                                          user=user):
        return None
    db_labbook_version = db.query(models.Version).filter_by(
        id=version_pk, object_id=labbook_pk).first()
    if db_labbook_version is None:
        return None
    # renaming and json.dumps for schema
    return db_labbook_version.version_metadata


def restore_labbook_version(db: Session, labbook_pk, version_pk, user):
    if not check_for_labbook_admin_access(db=db, labbook_pk=labbook_pk,
                                          user=user):
        return None

    db_labbook_version = db.query(models.Version).filter_by(
        id=version_pk, object_id=labbook_pk).first()
    if db_labbook_version is None:
        return None
    version_metadata = db_labbook_version.version_metadata

    number = db_labbook_version.number

    summary = f'restored from LabbookVersion v{number} '
    # 1 .restore child elements content, description,...
    for elem in version_metadata['child_elements']:
        if elem['type'] == 'Note':
            version = db.get(models.Version, 
                elem['child_object_version_id'])
            content = version.version_metadata['content']
            subject = version.version_metadata['subject']
            note_version_service.add_note_version(db=db,
                                                  note_pk=elem[
                                                      'child_object_id'],
                                                  summary=summary,
                                                  user=user,
                                                  restored_content=content,
                                                  restored_subject=subject)

        if elem['type'] == 'Picture':
            version = db.get(models.Version, 
                elem['child_object_version_id'])
            title = version.version_metadata['title']
            canvas_content = version.version_metadata['canvas_content']
            picture_version_service.add_picture_version(db=db,
                                                        picture_pk=elem[
                                                            'child_object_id'],
                                                        summary=summary,
                                                        restored_title=title,
                                                        restored_canvas_content=canvas_content,
                                                        user=user)
        if elem['type'] == 'File':
            version = db.get(models.Version, 
                elem['child_object_version_id'])
            title = version.version_metadata['title']
            description = version.version_metadata['description']
            file_version_service.add_file_version(db=db,
                                                  file_pk=elem[
                                                      'child_object_id'],
                                                  summary=summary,
                                                  restored_title=title,
                                                  restored_description=description,
                                                  user=user)

    # 2. restore child elements position
    update_all_lb_childelements_from_version(db=db, labbook_pk=labbook_pk,
                                             labbook_childelems=
                                             version_metadata['child_elements'])

    summary = f'restored from v{db_labbook_version.number}'
    version_metadata = db_labbook_version.version_metadata

    restored_metadata = {
        'title': version_metadata['title'],
        'description': version_metadata['description'],
    }

    db_labbook = add_labbook_version(
        db=db,
        labbook_pk=labbook_pk,
        summary=summary,
        restored_metadata=restored_metadata,
        user=user,
    )

    return db_labbook


def update_all_lb_childelements_from_version(db: Session,
                                             labbook_pk,
                                             labbook_childelems):
    current_labbookelements = db.query(models.Labbookchildelement).filter_by(
        labbook_id=labbook_pk, deleted=False).all()

    child_elem_ids = []

    for lb_childelem in labbook_childelems:
        elem = db.get(models.Labbookchildelement, 
            lb_childelem['child_element_id'])
        # we need this to exclude removed elements
        if elem:
            child_elem_ids.append(lb_childelem['child_element_id'])
            elem.position_x = lb_childelem['position_x']
            elem.position_y = lb_childelem['position_y']
            elem.width = lb_childelem['width']
            elem.height = lb_childelem['height']
            try:
                db.commit()
            except SQLAlchemyError as e:
                logger.error(e)

    for curr_elem in current_labbookelements:
        if str(curr_elem.id) not in child_elem_ids:
            if curr_elem.child_object_content_type == 30:
                note_to_update = db.get(models.Note, 
                    curr_elem.child_object_id)

                note_to_update.deleted = True
                note_to_update.last_modified_at = datetime.datetime.now()
                curr_elem.deleted = True
                curr_elem.last_modified_at = datetime.datetime.now()

                try:
                    db.commit()
                except SQLAlchemyError as e:
                    logger.error(e)

            if curr_elem.child_object_content_type == 40:
                pic_to_update = db.get(models.Picture, 
                    curr_elem.child_object_id)

                pic_to_update.deleted = True
                pic_to_update.last_modified_at = datetime.datetime.now()
                curr_elem.deleted = True
                curr_elem.last_modified_at = datetime.datetime.now()

                try:
                    db.commit()
                except SQLAlchemyError as e:
                    logger.error(e)

            if curr_elem.child_object_content_type == 50:
                file_to_update = db.get(models.File, 
                    curr_elem.child_object_id)

                file_to_update.deleted = True
                file_to_update.last_modified_at = datetime.datetime.now()
                curr_elem.deleted = True
                curr_elem.last_modified_at = datetime.datetime.now()

                try:
                    db.commit()
                except SQLAlchemyError as e:
                    logger.error(e)


def add_labbook_version(db: Session, labbook_pk, summary, user,
                        restored_metadata):
    if not check_for_labbook_admin_access(db=db, labbook_pk=labbook_pk,
                                          user=user):
        return None
    db_labbook = db.get(models.Labbook, labbook_pk)
    if db_labbook is not None:
        number = 1
        last_db_labbook_version = db.query(models.Version).filter_by(
            object_id=labbook_pk).order_by(models.Version.number.desc()).first()
        if last_db_labbook_version:
            number = last_db_labbook_version.number + 1

        if restored_metadata is not None:
            db_labbook.title = restored_metadata['title']
            db_labbook.description = restored_metadata['description']
            try:
                db.commit()
            except SQLAlchemyError as e:
                logger.error(e)
                db.close()
                return db_labbook
            db.refresh(db_labbook)
        # removed elements do not appear in query
        query = db.query(models.Labbookchildelement).filter_by(
            labbook_id=labbook_pk, deleted=False).order_by(
            models.Labbookchildelement.position_y).all()

        child_elements = []

        elem_summary = f'v{number} of labbook {db_labbook.title}'
        for elem in query:
            if elem.child_object_content_type == 30:
                child_object_version = \
                    note_version_service.add_note_version(db=db,
                                                          note_pk=elem.child_object_id,
                                                          summary=elem_summary,
                                                          user=user
                                                          )[
                        1]
                note = db.get(models.Note, elem.child_object_id)
                child_elements.append(
                    {"width": elem.width,
                     "height": elem.height,
                     "position_x": elem.position_x,
                     "position_y": elem.position_y,
                     "lab_book_id": str(elem.labbook_id),
                     "child_object_id": str(elem.child_object_id),
                     "child_element_id": str(elem.id),
                     "metadata_version": elem.version_number,
                     "child_object_version_id": str(child_object_version.id),
                     "child_object_version_number": child_object_version.number,
                     "child_object_content_type_id": child_object_version.content_type_pk,
                     'type': 'Note',
                     "content_type": note_content_type_model,
                     "display_name": note.subject,
                     "version_number": child_object_version.number,
                     "viewable": True
                     }
                )
            if elem.child_object_content_type == 40:
                child_object_version = \
                    picture_version_service.add_picture_version(db=db,
                                                                picture_pk=elem.child_object_id,
                                                                summary=elem_summary,
                                                                user=user)[
                        1]
                picture = db.get(models.Picture, elem.child_object_id)
                child_elements.append(
                    {"width": elem.width,
                     "height": elem.height,
                     "position_x": elem.position_x,
                     "position_y": elem.position_y,
                     "lab_book_id": str(elem.labbook_id),
                     "child_object_id": str(elem.child_object_id),
                     "child_element_id": str(elem.id),
                     "metadata_version": elem.version_number,
                     "child_object_version_id": str(child_object_version.id),
                     "child_object_version_number": child_object_version.number,
                     "child_object_content_type_id": child_object_version.content_type_pk,
                     'type': 'Picture',
                     "content_type": picture_content_type_model,
                     "display_name": picture.title,
                     "version_number": child_object_version.number,
                     "viewable": True
                     }
                )
            if elem.child_object_content_type == 50:
                child_object_version = file_version_service.add_file_version(db=db,
                                                                             file_pk=elem.child_object_id,
                                                                             summary=elem_summary,
                                                                             user=user)[
                    1]
                file = db.get(models.File, elem.child_object_id)
                child_elements.append(
                    {"width": elem.width,
                     "height": elem.height,
                     "position_x": elem.position_x,
                     "position_y": elem.position_y,
                     "lab_book_id": str(elem.labbook_id),
                     "child_object_id": str(elem.child_object_id),
                     "child_element_id": str(elem.id),
                     "metadata_version": elem.version_number,
                     "child_object_version_id": str(child_object_version.id),
                     "child_object_version_number": child_object_version.number,
                     "child_object_content_type_id": child_object_version.content_type_pk,
                     'type': 'File',
                     "content_type": file_content_type_model,
                     "display_name": file.title,
                     "version_number": child_object_version.number,
                     "viewable": True
                     }
                )

        version_metadata = {
            'title': db_labbook.title,
            'description': db_labbook.description,
            'child_elements': child_elements,
            'metadata': [],
            'projects': [],
            'metadata_version': 1
        }

        db_labbook_version = models.Version(
            object_id=labbook_pk,
            version_metadata=version_metadata,
            number=number,
            summary=summary,
            display=summary,
            content_type_pk=picture_content_type_version,
            created_at=datetime.datetime.now(),
            created_by_id=user.id,
            last_modified_at=datetime.datetime.now(),
            last_modified_by_id=user.id
        )

        db.add(db_labbook_version)
        try:
            db.commit()
        except SQLAlchemyError as e:
            logger.error(e)
            db.close()
            return db_labbook
        db.refresh(db_labbook_version)

        db_user_created = db.get(models.User, db_labbook.created_by_id)
        db_user_modified = db.get(models.User,
            db_labbook.last_modified_by_id)
        db_labbook.created_by = db_user_created
        db_labbook.last_modified_by = db_user_modified

    return db_labbook
