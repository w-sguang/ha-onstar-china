"""常量定义。"""
DOMAIN = "onstar_cn"

CONF_USERNAME = "username"        # idpUserId (形如 LADPA017243106)
CONF_PERM_TOKEN = "perm_token"    # 长期刷新令牌
CONF_VIN = "vin"
CONF_PIN = "pin"                  # 服务密码：锁车/解锁/远程启动等写操作需要
CONF_GEOCODE = "geocode"          # 是否把车辆位置逆地理编码成中文地址（发往 OpenStreetMap）

BASE = "https://api.shanghaionstar.com"
# 近期行程的轨迹/评分接口只挂在 www 的 mssos 网关上（api 网关会返回 401），
# 行程列表两个网关都支持，统一走 mssos。
TRAIL_BASE = "https://www.onstar.com.cn/mssos"
CLIENT_INFO = "Mac_OS_wx111113_zh-CN_Mac17,4_jGQrHX0vOjmM3aDe4AvAmw=="
CLIENT_VERSION = "11.1.3"
AES_KEY = b"360fe65ae392fec2"     # key == iv

UPDATE_INTERVAL = 30 * 60         # 秒；车况轮询间隔
TRAIL_PAGE_SIZE = 20              # 近期行程每次拉取的条数（够算「今日」统计）
TRACK_CACHE_MAX = 12              # 轨迹缓存上限（最近一趟自动拉，其余按需拉）
SCORE_CACHE_MAX = 30              # 驾驶评分按日期缓存上限
TRIP_REFRESH_DELAY = 15           # 秒；轮询发现新行程后等一下再下发 diagnostics
TRIP_REFRESH_MIN_GAP = 300        # 秒；两次「新行程刷新」的最小间隔，防止抖动
TOKEN_MARGIN = 180                # 提前刷新秒数
PIN_TTL = 300                     # 秒；服务密码校验会话缓存时间
EVENT_COMMAND = "onstar_cn_command"  # 指令结果事件

CMD_START = "start"
CMD_CANCEL_START = "cancelStart"
CMD_LOCK = "lockDoor"
CMD_UNLOCK = "unlockDoor"
CMD_FLASH = "alert"
CMD_CANCEL_FLASH = "cancelAlert"
CMD_LOCATION = "location"
CMD_DIAGNOSTICS = "diagnostics"

# 需要先校验服务密码的指令（只读不受影响）
# 注意：车辆位置(location)在小程序里也是 verifyPin=1，必须带服务密码
CMDS_NEED_PIN = {
    CMD_LOCK, CMD_UNLOCK, CMD_START, CMD_CANCEL_START, CMD_FLASH, CMD_CANCEL_FLASH,
    CMD_LOCATION,
}
