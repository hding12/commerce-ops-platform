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
    def __init__(self, directory=None, *, profile=None, approved_bottom_crops=None, approved_foregrounds=None):
        self.approved_foregrounds = dict(approved_foregrounds or {})
        if profile is None:
            profile = 'paris-background-v1' if self.approved_foregrounds else 'paris-outpaint-v1'
        if profile not in ('paris-outpaint-v1', 'paris-outpaint-v2', 'paris-background-v1', 'paris-background-v2'):
            raise InvalidStateError('unsupported Paris outpaint profile')
        self.profile = profile
        if self.approved_foregrounds and approved_bottom_crops:
            raise InvalidStateError("background and crop approvals cannot be mixed")
        if self.profile in ('paris-background-v1', 'paris-background-v2') and not self.approved_foregrounds:
            raise InvalidStateError('background profile requires reviewed foreground evidence')
        if self.profile not in ('paris-background-v1', 'paris-background-v2') and self.approved_foregrounds:
            raise InvalidStateError('foreground evidence requires an explicit background profile')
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
        if self.profile in ('paris-background-v1','paris-background-v2'):
            if evidence is None:
                raise InvalidStateError('every selected background view requires reviewed foreground evidence')
            return self._verify_foreground(original, image, fmt, derived, evidence, self.profile)
        retained = self.approved_bottom_crops.get(hashlib.sha256(source).hexdigest(), height)
        min_width = 800 if self.profile == 'paris-outpaint-v2' else 1000
        out_width = max(1000, width) if self.profile == 'paris-outpaint-v2' else width
        x = (out_width - width) // 2 if self.profile == 'paris-outpaint-v2' else 0
        if (width != height or width < min_width or fmt != 'PNG'
                or not height//2 <= retained <= height
                or image.size != (out_width,(out_width*7+4)//5)
                or image.crop((x,0,x+width,retained)).tobytes() != original.crop((0,0,width,retained)).tobytes()):
            raise InvalidStateError('outpaint must preserve every original pixel in a lossless portrait PNG')
        return image.size

    def foreground_evidence(self, source_sha):
        from copy import deepcopy
        return deepcopy(self.approved_foregrounds.get(source_sha))

    @staticmethod
    def _verify_foreground(original, image, fmt, derived, evidence, profile):
        from PIL import Image, ImageDraw, ImageChops
        from commerce_ops.application.channel.paris_foreground import validate_foreground
        width, height = original.size
        try:
            validate_foreground(evidence, width, height, hashlib.sha256(derived).hexdigest(), profile=profile)
            x, y = evidence['offset']
            is_v2 = profile == 'paris-background-v2'
            output_size = (max(1000,width),(max(1000,width)*7+4)//5) if is_v2 else (width,(width*7+4)//5)
            if (width != height or width < (800 if is_v2 else 1000) or fmt != 'PNG'
                    or image.size != output_size):
                raise ValueError
            mask=Image.new('L', original.size)
            ImageDraw.Draw(mask).polygon([tuple(p) for p in evidence['polygon']], fill=255)
            min_protected = 90000 if profile == 'paris-background-v2' else width*height//3
            if sum(mask.histogram()[1:]) < min_protected:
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
