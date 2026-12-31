"""Independent modern EV charging-pile world, sharing only audited mechanics."""
from .world_parking import ParkingWorld

EVS = (
    ("老头乐", 0, 3, "mint"),
    ("微型电动车", 220, 5, "cream"),
    ("新能源轿车", 650, 9, "blue"),
    ("旗舰电动 SUV", 1500, 15, "silver"),
    ("电动超跑", 3800, 25, "gold"),
)


class ChargingWorld(ParkingWorld):
    prefix="ch_"
    mode="charging"
    cars=EVS
    max_seconds=6*3600

    @staticmethod
    def _modern(message):
        # Fixed state notices; identifiers and client arguments never enter SQL.
        for old,new in (
            ("车库已创建","充电站已创建"),("车位","充电桩"),("停车场","充电站"),("停车","充电"),
            ("贴条","拔枪罚款"),("车辆已经离开","车辆已经断开充电"),("车辆已离开","车辆已断开充电"),
            ("收车","拔枪结算"),("相互停放的车辆","相互充电的车辆"),
            ("车库名额","充电站名额"),("车库","充电站"),("计费","计奖励"),
        ):message=message.replace(old,new)
        return message

    def action(self,uid,data,now):
        try:return self._modern(super().action(uid,data,now))
        except ValueError as exc:raise ValueError(self._modern(str(exc))) from None

    def admin_view(self,now):
        s=self.stats(now)
        return dict(text=f"抢充电桩 · 新充电 {'开放' if self._enabled() else '暂停'}\n玩家 {s['players']} 人 · 充电中 {s['parked']} 辆\n3–12 个充电桩；每整分钟充电奖励；6 小时自动结算；站主拔枪分走 30%。暂停不阻止断开、罚款和结算。",
                    actions=[("parking_off" if self._enabled() else "parking_on","暂停新充电" if self._enabled() else "开放新充电")])

    def admin(self,key,now):
        return self._modern(super().admin(key,now))
