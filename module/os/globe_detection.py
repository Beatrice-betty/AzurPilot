"""
大世界全球地图检测模块。

负责全球地图 (Globe Map) 的图像检测和定位，通过单应性变换和
模板匹配确定当前摄像机在全球地图中的位置。

主要类:
    GlobeDetection: 全球地图检测器，通过模板匹配定位当前摄像机位置。

检测流程:
    1. 加载预处理好的全球地图边界图像 (GLOBE_MAP)。
    2. 对游戏截图进行透视变换和边界提取。
    3. 将提取的边界与全球地图进行模板匹配 (cv2.matchTemplate)。
    4. 根据匹配结果计算摄像机在全球地图坐标系中的位置。

坐标系:
    globe 坐标系: 全球地图的二维坐标系，原点为地图左上角，
        范围约为 (0, 0) 到 GLOBE_MAP_SHAPE (2570, 1696)。
    screen 坐标系: 1280x720 的屏幕像素坐标系。
    homo_center: 单应性变换后的屏幕中心在全球地图坐标系中的位置。
"""
import time

import cv2
import numpy as np

from module.base.decorator import cached_property
from module.base.utils import area_offset, float2str, load_image
from module.config.config import AzurLaneConfig
from module.logger import logger
from module.map_detection.homography import Homography
from module.map_detection.perspective import Perspective
from module.map_detection.utils import perspective_transform

GLOBE_MAP = './assets/map_detection/os_globe_map.png'
# WSAtlas.spriteBaseSize in Lua, scaled to the rectified atlas.
GLOBE_MAP_SCALE = 1.25
GLOBE_MAP_SHAPE = (round(2048 * GLOBE_MAP_SCALE), round(1347 * GLOBE_MAP_SCALE))


class GlobeDetection:
    """全球地图检测器。

    通过单应性变换和模板匹配，在大世界模式下确定当前摄像机
    在全球地图中的位置。支持屏幕坐标与全球地图坐标的双向转换。

    Examples:
        globe = GlobeDetection(AzurLaneConfig('template'))
        globe.load(image)

    Logs:
                  globe_center: (1305, 325)
        0.062s      similarity: 0.354

    Attributes:
        globe (np.ndarray): 预处理后的全球地图边界图像。
        homo_center (tuple[int, int]): 屏幕中心在全球地图坐标系中的位置。
        center_loca (tuple[float, float]): 当前摄像机在全球地图坐标系中的位置。
        config (AzurLaneConfig): 配置对象。
        perspective (Perspective): 透视检测器。
        homography (Homography): 单应性变换器。
    """
    # Atlas pixels per screen pixel at the camera center.
    MAP_SCALE = 1.0713
    # world/mark/guangzhu groups 1 and 2 sit at local Y = 0.2.
    # Lua's PIXEL_PER_UNIT is 100. Express height in rectified atlas pixels.
    VORTEX_HEIGHT = 0.2 * 100 * GLOBE_MAP_SCALE
    PITCH = np.deg2rad(60)
    HORIZON_DISTANCE = 1080.  # screen center to vanishing line, in pixels

    globe = None
    center_loca: tuple

    def __init__(self, config):
        """初始化全球地图检测器。

        Args:
            config (AzurLaneConfig): 配置对象，包含全球地图检测相关参数。
        """
        self.config = config
        self.perspective = Perspective(config)
        self.homography = Homography(config)

    def load_globe_map(self):
        """加载全球地图资源和单应性变换矩阵。

        必须在进行任何全球地图操作前调用。仅首次调用时实际加载，
        后续调用直接返回 False。

        Returns:
            bool: 首次加载成功返回 True，已加载返回 False。
        """
        if self.homography.homo_loaded:
            return False

        logger.info('[大世界-检测] 加载大世界地图')

        # Binary borders extracted from the world/map/map_line sprite.
        image = load_image(GLOBE_MAP)
        pad = self.config.OS_GLOBE_IMAGE_PAD
        image = np.pad(image, ((pad, pad), (pad, pad)), mode='constant', constant_values=0)
        image = cv2.resize(image, None, fx=self.config.OS_GLOBE_IMAGE_RESIZE, fy=self.config.OS_GLOBE_IMAGE_RESIZE)
        self.globe = image

        self.homography.set_matrix(self._projection(), self.config.SCREEN_SIZE, overflow=False, align_origin=True)
        self.homo_center = self.screen2globe([self.config.SCREEN_CENTER])[0]
        return True

    def _projection(self):
        """Rectify screen coordinates relative to the camera's ground intersection."""
        cx, cy = self.config.SCREEN_CENTER
        center = np.array([[1., 0., -cx], [0., 1., -cy], [0., 0., 1.]])
        rectify = np.array([[self.MAP_SCALE, 0., 0.],
                            [0., self.MAP_SCALE / np.sin(self.PITCH), 0.],
                            [0., 1. / self.HORIZON_DISTANCE, 1.]])
        return rectify @ center

    @cached_property
    def vortex(self) -> Homography:
        """Rectify the elevated core onto the same canvas as the ground."""
        # Parallel planes share a vanishing line. Scale around the center ray
        # and account for its intersection with the higher plane being nearer.
        x, y = self.homo_center
        camera_height = self.MAP_SCALE * self.HORIZON_DISTANCE * np.cos(self.PITCH)
        ratio = 1 - self.VORTEX_HEIGHT / camera_height
        shift = self.VORTEX_HEIGHT / np.tan(self.PITCH)
        transform = np.array([[ratio, 0., (1 - ratio) * x],
                              [0., ratio, (1 - ratio) * y + shift],
                              [0., 0., 1.]])
        vortex = Homography(self.config)
        vortex.set_canvas(transform @ self.homography.homo_data, self.homography.homo_size)
        return vortex

    @cached_property
    def stronghold(self) -> 'StrongholdDetector':
        return StrongholdDetector()

    def screen2globe(self, points):
        """将屏幕坐标转换为全球地图坐标。

        Args:
            points (np.ndarray): 屏幕坐标点数组。

        Returns:
            np.ndarray: 对应的全球地图坐标点数组。
        """
        return perspective_transform(points, self.homography.homo_data)

    def globe2screen(self, points):
        """将全球地图坐标转换为屏幕坐标。

        Args:
            points (np.ndarray): 全球地图坐标点数组。

        Returns:
            np.ndarray: 对应的屏幕坐标点数组。
        """
        return perspective_transform(points, self.homography.homo_invt)

    def predict_stronghold(self, image, location, camera):
        """在悬浮漩涡平面定位塞壬要塞红漩涡核心并垂直投影回海面点击点。"""
        point = location - camera + self.homo_center
        patch = self.vortex.warp(image, area_offset(self.stronghold.area, point))
        offset = self.stronghold.match(patch)
        if offset is None:
            return None
        # Drop the core vertically by projecting the same horizontal point
        # on the map plane. Never intersect the original screen ray twice.
        u, v = self.globe2screen([point + offset])[0]
        return round(u), round(v)

    def find_peaks(self, image, para):
        """提取图像中的海域边缘峰值特征。

        Args:
            image (np.ndarray): 输入图像数据。
            para (dict): 传递给 scipy.signal.find_peaks 的参数字典。

        Returns:
            np.ndarray: 单色边界图像，边缘为白色，其余为黑色。
        """
        r, g, b = cv2.split(image)
        # b = cv2.add(cv2.multiply(g, 0.6), cv2.multiply(b, 0.4))
        # image = cv2.subtract(b, r)
        cv2.convertScaleAbs(g, alpha=0.6, dst=g)
        cv2.convertScaleAbs(b, alpha=0.4, dst=b)
        cv2.add(g, b, dst=b)
        cv2.subtract(b, r, dst=b)
        image = b

        hori = self.perspective.find_peaks(image, is_horizontal=True, param=para, mask=None)
        vert = self.perspective.find_peaks(image, is_horizontal=False, param=para, mask=None)
        image = cv2.bitwise_or(hori, vert)

        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
        cv2.dilate(image, kernel, dst=image)

        return image

    def load(self, image):
        """从截图中检测当前摄像机在全球地图中的位置。

        对截图进行透视变换和边界提取后，与预加载的全球地图进行模板匹配，
        计算当前摄像机位置并存储到 self.center_loca。

        Args:
            image (np.ndarray): 当前游戏截图（1280x720）。

        Logs:
            globe_center: 摄像机在全球地图坐标系中的位置。
            similarity: 模板匹配相似度（低于 0.1 时发出警告）。
        """
        self.load_globe_map()
        start_time = time.time()

        local = self.find_peaks(self.homography.warp(image), para=self.config.OS_LOCAL_FIND_PEAKS_PARAMETERS)
        local = local.astype(np.uint8)
        local = cv2.resize(local, None, fx=self.config.OS_GLOBE_IMAGE_RESIZE, fy=self.config.OS_GLOBE_IMAGE_RESIZE)

        result = cv2.matchTemplate(self.globe, local, cv2.TM_CCOEFF_NORMED)
        _, similarity, _, loca = cv2.minMaxLoc(result)
        loca = np.array(loca) / self.config.OS_GLOBE_IMAGE_RESIZE
        # Align the rasterized map_line borders to the atlas anchors.
        loca = tuple(self.homo_center + loca - self.config.OS_GLOBE_IMAGE_PAD + (0.5, 0.75))
        self.center_loca = loca

        time_cost = round(time.time() - start_time, 3)
        logger.attr_align('全球地图中心', loca)
        logger.attr_align('相似度', float2str(similarity), front=float2str(time_cost) + 's')
        if similarity < 0.1:
            logger.warning('[大世界-检测] 匹配大世界地图时相似度过低')


class StrongholdDetector:
    """在透视校正后的大世界局部图块中匹配塞壬要塞漩涡核心。"""

    SEARCH = 12

    def __init__(self):
        self.template = load_image('./assets/map_detection/os_stronghold.png')
        half = self.template.shape[0] // 2 + self.SEARCH
        self.area = (-half, -half, half + 1, half + 1)
        y, x = np.ogrid[-half:half+1, -half:half+1]
        radius2 = x*x + y*y
        self.core = (radius2 < 10**2).astype(np.uint8)
        self.ring = ((radius2 > 20**2) & (radius2 < 30**2)).astype(np.uint8)

    def match(self, patch):
        """返回校正 RGB 图块中的漩涡核心偏移，未命中返回 None。"""
        # A red core can remain visible even when the surrounding glow is bright.
        r, g, _, _ = cv2.mean(patch, self.core)
        contrast = r - cv2.mean(patch, self.ring)[0]
        strong_red = r - g >= 110
        if contrast < (10 if strong_red else 35):
            return None
        feature = cv2.subtract(cv2.extractChannel(patch, 0), cv2.extractChannel(patch, 1))
        scores = cv2.matchTemplate(feature, self.template, cv2.TM_CCOEFF_NORMED)
        _, score, _, peak = cv2.minMaxLoc(scores)
        dx, dy = peak[0] - self.SEARCH, peak[1] - self.SEARCH
        if score < 0.20:
            return None
        if max(abs(dx), abs(dy)) == self.SEARCH:
            # A clipped peak cannot refine the ground tap. Keep the zone anchor.
            return (0, 0) if strong_red else None
        return dx, dy
