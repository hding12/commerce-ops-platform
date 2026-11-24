"""Explicit reviewed foreground geometry; never infer a product mask automatically."""
import re


def validate_foreground(evidence, width, height, target_sha):
    if (not isinstance(evidence, dict) or set(evidence) != {'polygon','offset','derived_sha256'}
            or evidence['derived_sha256'] != target_sha
            or not re.fullmatch(r'[0-9a-f]{64}', str(target_sha))):
        raise ValueError('invalid foreground target binding')
    polygon, offset = evidence['polygon'], evidence['offset']
    if (not isinstance(polygon, list) or not 3 <= len(polygon) <= 64
            or not isinstance(offset, list) or len(offset) != 2
            or any(type(v) is not int for v in offset)
            or offset[0] != 0 or not 0 <= offset[1] <= (width*7+4)//5-height):
        raise ValueError('invalid foreground offset')
    if any(not isinstance(p,list) or len(p)!=2 or any(type(v) is not int for v in p)
           or not 0 <= p[0] < width or not 0 <= p[1] < height for p in polygon):
        raise ValueError('invalid foreground polygon')
    area=abs(sum(a[0]*b[1]-b[0]*a[1] for a,b in zip(polygon,polygon[1:]+polygon[:1])))/2
    if area < width*height/3:
        raise ValueError('foreground protection too small')
