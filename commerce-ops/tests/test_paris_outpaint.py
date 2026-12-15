import hashlib
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image
from commerce_ops.application.contracts import InvalidStateError
from commerce_ops.infrastructure.media.paris_outpaint import PreparedParisOutpaintRenderer


def encode(image,fmt='PNG'):
    b=BytesIO();image.save(b,fmt);return b.getvalue()


@pytest.fixture
def images(tmp_path):
    source_image=Image.new('RGB',(1000,1000),'#804020')
    source_image.putpixel((300,400),(1,2,3))
    source=encode(source_image)
    derived=Image.new('RGB',(1000,1400),'#a09080');derived.paste(source_image,(0,0))
    data=encode(derived);name=hashlib.sha256(source).hexdigest()+'.png'
    (tmp_path/name).write_bytes(data)
    return source,data,name


def test_import_and_verify_preserve_every_source_pixel(tmp_path,images):
    source,data,_=images
    renderer=PreparedParisOutpaintRenderer(tmp_path)
    assert renderer.render(source)==data
    assert renderer.verify(source,data)==(1000,1400)
    with pytest.raises(InvalidStateError):PreparedParisOutpaintRenderer().render(source)


def test_v2_accepts_800_source_and_centers_original_pixels(tmp_path):
    source_image=Image.new('RGB',(800,800),'#123456');source_image.putpixel((0,0),(1,2,3))
    source=encode(source_image)
    canvas=Image.new('RGB',(1000,1400),'#abcdef');canvas.paste(source_image,(100,0))
    data=encode(canvas);(tmp_path/(hashlib.sha256(source).hexdigest()+'.png')).write_bytes(data)
    renderer=PreparedParisOutpaintRenderer(tmp_path,profile='paris-outpaint-v2')
    assert renderer.render(source)==data
    assert renderer.verify(source,data)==(1000,1400)
    changed=canvas.copy();changed.putpixel((100,0),(9,9,9))
    with pytest.raises(InvalidStateError):renderer.verify(source,encode(changed))


def test_v2_rejects_non_square_source(tmp_path):
    source=encode(Image.new('RGB',(800,700),'#123456'))
    output=encode(Image.new('RGB',(1000,1400),'#abcdef'))
    with pytest.raises(InvalidStateError):
        PreparedParisOutpaintRenderer(tmp_path,profile='paris-outpaint-v2').verify(source,output)


@pytest.mark.parametrize('change',['pixel','size','lossy','truncated','animated'])
def test_rejects_altered_original_or_invalid_output(images,change):
    source,data,_=images;image=Image.open(BytesIO(data)).convert('RGB')
    if change=='pixel':image.putpixel((300,400),(1,2,4));data=encode(image)
    elif change=='size':data=encode(image.resize((1001,1400)))
    elif change=='lossy':data=encode(image,'JPEG')
    elif change=='truncated':data=data[:100]
    else:
        b=BytesIO();image.save(b,'PNG',save_all=True,append_images=[Image.new('RGB',image.size,'blue')]);data=b.getvalue()
    with pytest.raises(InvalidStateError):PreparedParisOutpaintRenderer().verify(source,data)


def test_missing_and_symlink_inputs_are_not_followed(tmp_path,images):
    source,data,name=images;path=tmp_path/name;path.unlink()
    renderer=PreparedParisOutpaintRenderer(tmp_path)
    with pytest.raises(InvalidStateError):renderer.render(source)
    other=tmp_path/'synthetic-other.png';other.write_bytes(data);path.symlink_to(other)
    with pytest.raises(InvalidStateError):renderer.render(source)
    root_link=tmp_path/'root-link';root_link.symlink_to(tmp_path,target_is_directory=True)
    with pytest.raises(InvalidStateError):PreparedParisOutpaintRenderer(root_link)


def test_changed_prepared_image_never_passes_as_original(tmp_path,images):
    source,_,name=images
    (tmp_path/name).write_bytes(encode(Image.new('RGB',(1000,1400),'red')))
    with pytest.raises(InvalidStateError):PreparedParisOutpaintRenderer(tmp_path).render(source)


def test_explicit_bottom_crop_preserves_retained_pixels_and_default_rejects(tmp_path, images):
    source,data,name=images
    image=Image.open(BytesIO(data)).convert('RGB')
    image.paste('#a09080',(0,700,1000,1400));cropped=encode(image)
    (tmp_path/name).write_bytes(cropped)
    sha=hashlib.sha256(source).hexdigest()
    with pytest.raises(InvalidStateError):PreparedParisOutpaintRenderer(tmp_path).render(source)
    renderer=PreparedParisOutpaintRenderer(tmp_path,approved_bottom_crops={sha:700})
    assert renderer.render(source)==cropped
    assert renderer.crop_evidence(sha)=={'retain_height':700,'reason':'remove_bottom_promotional_strip'}
    image.putpixel((300,400),(0,0,0))
    with pytest.raises(InvalidStateError):renderer.verify(source,encode(image))
    with pytest.raises(InvalidStateError):
        PreparedParisOutpaintRenderer(tmp_path,approved_bottom_crops={sha:499}).verify(source,cropped)
