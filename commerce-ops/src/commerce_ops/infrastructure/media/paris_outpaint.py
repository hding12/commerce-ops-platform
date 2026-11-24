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
    def __init__(self, directory=None, *, approved_bottom_crops=None, approved_foregrounds=None):
        self.approved_foregrounds = dict(approved_foregrounds or {})
        self.profile = "paris-background-v1" if self.approved_foregrounds else "paris-outpaint-v1"
        if self.approved_foregrounds and approved_bottom_crops:
            raise InvalidStateError("background and crop approvals cannot be mixed")
        self.approved_bottom_crops = dict(approved_bottom_crops or {})
        if any(not isinstance(k, str) or len(k) != 64 or any(c not in '0123456789abcdef' for c in k)
               or type(v) is not int or v < 1 for k,v in self.approved_bottom_crops.items()):
            raise InvalidStateError('invalid explicitly approved bottom crop')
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
        evidence = self.foreground_evidence(hashlib.sha256(source).hexdigest())
        if evidence is not None:
            return self._verify_foreground(original, image, fmt, derived, evidence)
        retained = self.approved_bottom_crops.get(hashlib.sha256(source).hexdigest(), height)
        if (width != height or width < 1000 or fmt != 'PNG'
                or not height//2 <= retained <= height
                or image.size != (width,(width*7+4)//5)
                or image.crop((0,0,width,retained)).tobytes() != original.crop((0,0,width,retained)).tobytes()):
            raise InvalidStateError('outpaint must preserve every original pixel in a lossless portrait PNG')
        return image.size

    def foreground_evidence(self, source_sha):
        from copy import deepcopy
        return deepcopy(self.approved_foregrounds.get(source_sha))

    @staticmethod
    def _verify_foreground(original, image, fmt, derived, evidence):
        from PIL import Image, ImageDraw, ImageChops
        from commerce_ops.application.channel.paris_foreground import validate_foreground
        width, height = original.size
        try:
            validate_foreground(evidence, width, height, hashlib.sha256(derived).hexdigest())
            x, y = evidence['offset']
            if (width != height or width < 1000 or fmt != 'PNG'
                    or image.size != (width,(width*7+4)//5)):
                raise ValueError
            mask=Image.new('L', original.size)
            ImageDraw.Draw(mask).polygon([tuple(p) for p in evidence['polygon']], fill=255)
            if sum(mask.histogram()[1:]) < width*height//3:
                raise ValueError
            actual=image.crop((x,y,x+width,y+height))
            diff=ImageChops.difference(original,actual)
            if any(ImageChops.multiply(channel,mask).getbbox() for channel in diff.split()):
                raise ValueError
        except (ValueError, TypeError, KeyError):
            raise InvalidStateError('approved foreground pixels or image binding changed') from None
        return image.size

    def crop_evidence(self, source_sha):
        retained = self.approved_bottom_crops.get(source_sha)
        return None if retained is None else {'retain_height': retained, 'reason': 'remove_bottom_promotional_strip'}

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
