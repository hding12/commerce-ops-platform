"""Import reviewed PNG outpaints; never redraw or resample the protected source."""
from __future__ import annotations

import hashlib
import os
import stat
import warnings
from io import BytesIO
from pathlib import Path

from commerce_ops.application.contracts import InvalidStateError

_LIMIT = 20 * 1024 * 1024


class PreparedParisOutpaintRenderer:
    def __init__(self, directory=None):
        self.directory = Path(directory) if directory is not None else None
        if self.directory is not None and (self.directory.is_symlink() or not self.directory.is_dir()):
            raise InvalidStateError('prepared outpaint directory must be a regular directory')

    @staticmethod
    def _decode(content):
        from PIL import Image, ImageFile
        if (not isinstance(content, bytes) or not content or len(content) > _LIMIT
                or ImageFile.LOAD_TRUNCATED_IMAGES):
            raise InvalidStateError('invalid outpaint image input')
        try:
            with warnings.catch_warnings():
                warnings.simplefilter('error', Image.DecompressionBombWarning)
                im = Image.open(BytesIO(content))
                if (im.format not in ('PNG','JPEG','WEBP') or getattr(im,'n_frames',1) != 1
                        or im.width * im.height > 24_000_000):
                    raise ValueError
                fmt=im.format
                im.load()
                return fmt,im.convert('RGBA')
        except Exception:
            raise InvalidStateError('outpaint image could not be decoded safely') from None

    def verify(self, source, derived):
        _,original=self._decode(source)
        fmt,image=self._decode(derived)
        width,height=original.size
        if (width != height or width < 1000 or fmt != 'PNG'
                or image.size != (width,(width*7+4)//5)
                or image.crop((0,0,width,height)).tobytes() != original.tobytes()):
            raise InvalidStateError('outpaint must preserve every original pixel in a lossless portrait PNG')
        return image.size

    def render(self, source):
        if self.directory is None:
            raise InvalidStateError('prepare requires reviewed model outpaints; white padding is not supported')
        name=hashlib.sha256(source).hexdigest()+'.png'
        try:
            root=os.open(self.directory,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
            try:
                fd=os.open(name,os.O_RDONLY|os.O_NOFOLLOW,dir_fd=root)
            finally:
                os.close(root)
            with os.fdopen(fd,'rb') as stream:
                info=os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= _LIMIT:
                    raise ValueError
                result=stream.read(_LIMIT+1)
        except Exception:
            raise InvalidStateError('the exact prepared outpaint is unavailable') from None
        self.verify(source,result)
        return result
