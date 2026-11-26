import gzip
import io
import zlib

from fastapi import HTTPException

from joeseln_backend.conf.base_conf import ELEM_MAXIMUM_SIZE

UPLOAD_LIMIT = ELEM_MAXIMUM_SIZE << 10


def decompress_upload(data: bytes) -> str:
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as compressed:
            decoded = compressed.read(UPLOAD_LIMIT + 1)
        if len(decoded) > UPLOAD_LIMIT:
            raise HTTPException(413, "Decompressed upload is too large")
        return decoded.decode("utf-8")
    except (OSError, EOFError, zlib.error, UnicodeDecodeError) as exc:
        raise HTTPException(400, "Invalid gzip upload") from exc
