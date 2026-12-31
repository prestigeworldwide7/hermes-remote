"""Check the sharp overlay's actual pixels, without taking any desktop captures."""
from io import BytesIO
from PIL import Image, ImageDraw
from viewport import Viewport


def test_sharp_corner_pixels_match_screen_position():
    img = Image.new('RGB', (360, 240), 'gray')
    draw = ImageDraw.Draw(img)
    crops = [(0,0,(230,20,20)), (300,0,(20,230,20)), (0,200,(20,20,230)), (300,200,(240,240,20)), (64,48,(200,20,200))]
    for x,y,color in crops:
        draw.rectangle((x,y,x+59,y+39), fill=color)
    viewport=Viewport(screen_w=180,screen_h=120,scale=2)
    viewport._capture_native=lambda dst,with_cursor=True: img.save(dst)
    for x,y,color in crops:
        data,meta=viewport.capture_region(x/2,y/2,30,20,out_width=60,with_cursor=False)
        frame=Image.open(BytesIO(data)).convert('RGB'); actual=frame.getpixel((30,20))
        assert isinstance(actual,tuple) and all(abs(a-b)<8 for a,b in zip(actual,color)), (x,y,color,actual)
        assert (meta['region_x'],meta['region_y'])==(x/2,y/2)
