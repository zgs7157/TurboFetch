"""生成应用图标（.ico，多尺寸）"""
import os
from PIL import Image, ImageDraw

SIZE = 256
img = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
d = ImageDraw.Draw(img)

# 圆角深色底
d.rounded_rectangle([8, 8, SIZE - 8, SIZE - 8], radius=52, fill=(13, 17, 23, 255),
                    outline=(35, 43, 54, 255), width=3)
# 顶部速度线（三条，长度递减）
for i, (y, w) in enumerate(((62, 118), (88, 92), (114, 66))):
    x0 = 128 - w // 2
    d.rounded_rectangle([x0, y, x0 + w, y + 9], radius=5, fill=(63, 185, 80, 255))
# 向下箭头
d.polygon([(128, 208), (92, 158), (112, 158), (112, 132), (144, 132),
          (144, 158), (164, 158)], fill=(63, 185, 80, 255))
# 托盘横线
d.rounded_rectangle([76, 214, 180, 222], radius=4, fill=(47, 129, 247, 255))

out_dir = os.path.dirname(os.path.abspath(__file__)).replace("\\icon.py", "")
ico = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app.ico")
sizes = [(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)]
img.save(ico, format="ICO", sizes=sizes)
print("icon:", ico, os.path.getsize(ico))
