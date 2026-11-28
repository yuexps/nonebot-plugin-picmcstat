from pathlib import Path

from pil_utils import BuildImage

MODULE_DIR = Path(__file__).parent
RES_DIR = MODULE_DIR / "res"

GRASS_RES_PATH = RES_DIR / "grass_side_carried.png"
DIRT_RES_PATH = RES_DIR / "dirt.png"
DEFAULT_ICON_PATH = RES_DIR / "default.png"

GRASS_RES = BuildImage.open(GRASS_RES_PATH)
DIRT_RES = BuildImage.open(DIRT_RES_PATH)
DEFAULT_ICON_RES = BuildImage.open(DEFAULT_ICON_PATH)

# 预先完成像素解码，避免多线程并发读取只读静态图时触发 Pillow 懒加载竞争
GRASS_RES.image.load()
DIRT_RES.image.load()
DEFAULT_ICON_RES.image.load()
