from module.eventstory.eventstory_base import EventStoryBase
from module.ui.ui import UI


class EventStory(UI):
    def run(self):
        # 国服、日服和国际服已切换到常规活动，联盟任务仍可能保留上期配置。
        if (self.config.SERVER == 'tw'
                and self.config.cross_get('Coalition.Campaign.Event') == 'coalition_20261124'
                and self.config.cross_get('Event.Campaign.Event') != 'event_20261203_cn'):
            from module.eventstory.eventstory_20261124 import EventStory20261124
            event = EventStory20261124(config=self.config, device=self.device)
            event.run()
            return

        event = EventStoryBase(config=self.config, device=self.device)
        event.run()
