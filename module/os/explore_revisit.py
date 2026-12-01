"""普通海域的月度失败记录。首轮和回访共用海域 ID，保留首次失败顺序。"""
import json
from pathlib import Path

from deploy.atomic import atomic_write
from deploy.config_transaction import config_transaction
from module.config.utils import get_os_reset_cycle, is_os_reset_cycle
from module.exception import GameStuckError
from module.logger import logger


class ExploreRevisits:
    directory = Path('cache/opsi-explore')

    def __init__(self, config, reset):
        self.path = self.directory / config.config_name / 'revisit.json'
        self.reset = reset
        self.zones = self._read()

    def _read(self):
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return {}
        if not is_os_reset_cycle(data['reset'], self.reset):
            return {}
        return {int(key): value for key, value in data['zones'].items()}

    def record(self, zone, reason, revisit):
        """原子保存已确认的结果，然后调用方才可推进路线断点。"""
        with config_transaction(self.path):
            if not is_os_reset_cycle(self.reset, get_os_reset_cycle()):
                raise GameStuckError('开荒期间跨月，保留新周期的回访记录')
            self.zones = self._read()
            if not revisit and zone in self.zones:
                return
            if reason:
                self.zones[zone] = dict(status='skipped' if revisit else 'pending', reason=reason)
                logger.warning(f'[开荒] 海域 {zone} {"回访后本月跳过" if revisit else "留待回访"}：{reason}')
            elif self.zones.pop(zone, None) is None:
                return
            else:
                logger.info(f'[开荒] 海域 {zone} 已压制，从回访列表移除')
            data = dict(reset=self.reset, zones=self.zones)
            atomic_write(str(self.path), json.dumps(data, ensure_ascii=False, indent=2))

    @property
    def pending(self):
        return [zone for zone, entry in self.zones.items() if entry['status'] == 'pending']


def route_progress(visited, total, failed):
    cleared = len(set(visited).difference(failed))
    return f'已完成百分之{100 * cleared / total:.2f}'
