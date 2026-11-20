"""Read at most 128 bytes from an exact already-published ML CDN image URL."""
import urllib.request
from commerce_ops.application.channel.public_media_reference import validate_public_url
from commerce_ops.application.contracts.errors import InvalidStateError


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise InvalidStateError('public image redirects are not supported')


def verify_public_image(url):
    validate_public_url(url)
    request = urllib.request.Request(url, headers={'Range': 'bytes=0-127', 'Accept-Encoding': 'identity'})
    try:
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=15) as response:
            if response.status not in (200, 206) or response.geturl() != url:
                raise InvalidStateError('the public source image is not available')
            mime = response.headers.get_content_type()
            prefix = response.read(128)
            signatures = {
                'image/jpeg': prefix.startswith(b'\xff\xd8\xff'),
                'image/png': prefix.startswith(b'\x89PNG\r\n\x1a\n'),
                'image/webp': prefix.startswith(b'RIFF') and prefix[8:12] == b'WEBP',
            }
            if not signatures.get(mime, False):
                raise InvalidStateError('the public source is not a supported image')
    except InvalidStateError:
        raise
    except Exception as exc:
        raise InvalidStateError('the public source image could not be verified') from exc
