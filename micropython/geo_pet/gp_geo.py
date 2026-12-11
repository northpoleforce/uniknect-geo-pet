# gp_geo.py - WGS-84/GCJ-02 纠偏、城市地理围栏匹配、10 城限定图鉴目录与射频换算

import math

_PI = math.pi
_A = 6378245.0
_EE = 0.00669342162296594323

# 10 座代表性城市图鉴目录：抵达 GNSS/LBS 坐标 85km 圈内自动解锁限定精灵、地标与特产零食
CITY_ATLAS = (
    {
        "code": "SH",
        "index": 1,
        "name": "上海",
        "ascii": "SHANGHAI",
        "lat": 31.230416,
        "lon": 121.473701,
        "landmark": "陆家嘴·张江科学城",
        "snack": "生煎小鱼干",
        "dex_pet": "霓虹江猫",
        "rarity": "SSR",
        "backdrop": "SKYLINE",
    },
    {
        "code": "BJ",
        "index": 2,
        "name": "北京",
        "ascii": "BEIJING",
        "lat": 39.904200,
        "lon": 116.407396,
        "landmark": "故宫角楼·中关村",
        "snack": "冰糖葫芦鱼饼",
        "dex_pet": "琉璃瓦猫",
        "rarity": "SSR",
        "backdrop": "PALACE",
    },
    {
        "code": "HZ",
        "index": 3,
        "name": "杭州",
        "ascii": "HANGZHOU",
        "lat": 30.274084,
        "lon": 120.155070,
        "landmark": "西湖断桥·钱塘江",
        "snack": "龙井茶酥",
        "dex_pet": "烟雨画舫猫",
        "rarity": "SR",
        "backdrop": "LAKE",
    },
    {
        "code": "CD",
        "index": 4,
        "name": "成都",
        "ascii": "CHENGDU",
        "lat": 30.572816,
        "lon": 104.066801,
        "landmark": "宽窄巷子·熊猫基地",
        "snack": "竹笋钵钵鱼",
        "dex_pet": "滚滚竹林猫",
        "rarity": "SSR",
        "backdrop": "BAMBOO",
    },
    {
        "code": "SZ",
        "index": 5,
        "name": "深圳",
        "ascii": "SHENZHEN",
        "lat": 22.543096,
        "lon": 114.057865,
        "landmark": "深圳湾·南山科技园",
        "snack": "椰子鸡肉干",
        "dex_pet": "湾畔极客猫",
        "rarity": "SR",
        "backdrop": "BAY",
    },
    {
        "code": "GZ",
        "index": 6,
        "name": "广州",
        "ascii": "GUANGZHOU",
        "lat": 23.129112,
        "lon": 113.264385,
        "landmark": "珠江新城·广州塔",
        "snack": "虾饺鲜鱼煲",
        "dex_pet": "早茶醒狮猫",
        "rarity": "SR",
        "backdrop": "TOWER",
    },
    {
        "code": "XA",
        "index": 7,
        "name": "西安",
        "ascii": "XIAN",
        "lat": 34.341574,
        "lon": 108.939770,
        "landmark": "大雁塔·古城墙",
        "snack": "肉夹馍脆饼",
        "dex_pet": "长安灯笼猫",
        "rarity": "SSR",
        "backdrop": "WALL",
    },
    {
        "code": "WH",
        "index": 8,
        "name": "武汉",
        "ascii": "WUHAN",
        "lat": 30.592849,
        "lon": 114.305539,
        "landmark": "黄鹤楼·东湖绿道",
        "snack": "热干面鱼丝",
        "dex_pet": "樱花江风猫",
        "rarity": "R",
        "backdrop": "RIVER",
    },
    {
        "code": "XM",
        "index": 9,
        "name": "厦门",
        "ascii": "XIAMEN",
        "lat": 24.479834,
        "lon": 118.089425,
        "landmark": "鼓浪屿·环岛路",
        "snack": "沙茶海鱼干",
        "dex_pet": "海风琴键猫",
        "rarity": "SR",
        "backdrop": "ISLAND",
    },
    {
        "code": "SY",
        "index": 10,
        "name": "三亚",
        "ascii": "SANYA",
        "lat": 18.252847,
        "lon": 109.511909,
        "landmark": "亚龙湾·天涯海角",
        "snack": "椰香金枪鱼",
        "dex_pet": "冲浪珊瑚猫",
        "rarity": "SSR",
        "backdrop": "BEACH",
    },
)

CITY_BY_CODE = {}
CITY_BY_INDEX = {}
for _c in CITY_ATLAS:
    CITY_BY_CODE[_c["code"]] = _c
    CITY_BY_INDEX[_c["index"]] = _c


def _out_of_china(lat, lon):
    return not (72.004 <= lon <= 137.8347 and 0.8293 <= lat <= 55.8271)


def _transform_lat(x, y):
    ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * _PI) + 20.0 * math.sin(2.0 * x * _PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(y * _PI) + 40.0 * math.sin(y / 3.0 * _PI)) * 2.0 / 3.0
    ret += (160.0 * math.sin(y / 12.0 * _PI) + 320.0 * math.sin(y * _PI / 30.0)) * 2.0 / 3.0
    return ret


def _transform_lon(x, y):
    ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * _PI) + 20.0 * math.sin(2.0 * x * _PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(x * _PI) + 40.0 * math.sin(x / 3.0 * _PI)) * 2.0 / 3.0
    ret += (150.0 * math.sin(x / 12.0 * _PI) + 300.0 * math.sin(x / 30.0 * _PI)) * 2.0 / 3.0
    return ret


def wgs84_to_gcj02(lat, lon):
    lat = float(lat)
    lon = float(lon)
    if _out_of_china(lat, lon):
        return round(lat, 6), round(lon, 6)
    dlat = _transform_lat(lon - 105.0, lat - 35.0)
    dlon = _transform_lon(lon - 105.0, lat - 35.0)
    radlat = lat / 180.0 * _PI
    magic = math.sin(radlat)
    magic = 1.0 - _EE * magic * magic
    sqrtmagic = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((_A * (1.0 - _EE)) / (magic * sqrtmagic) * _PI)
    dlon = (dlon * 180.0) / (_A / sqrtmagic * math.cos(radlat) * _PI)
    return round(lat + dlat, 6), round(lon + dlon, 6)


def haversine_km(lat1, lon1, lat2, lon2):
    r = 6371.0
    p1 = math.radians(float(lat1))
    p2 = math.radians(float(lat2))
    dp = math.radians(float(lat2) - float(lat1))
    dl = math.radians(float(lon2) - float(lon1))
    a = math.sin(dp * 0.5) ** 2 + math.cos(p1) * math.cos(p2) * (math.sin(dl * 0.5) ** 2)
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def match_city(lat, lon, max_radius_km=85.0):
    """根据 GNSS/LBS 经纬度匹配最近的中国城市图鉴，返回 (city_dict_or_None, dist_km)。"""
    best = None
    best_km = 999999.0
    for c in CITY_ATLAS:
        dkm = haversine_km(lat, lon, c["lat"], c["lon"])
        if dkm < best_km:
            best_km = dkm
            best = c
    if best is not None and best_km <= float(max_radius_km):
        return dict(best), round(best_km, 2)
    return None, round(best_km, 2)


def get_city_by_code(code):
    c = CITY_BY_CODE.get(str(code or "").upper())
    return dict(c) if c else None


def get_city_by_index(idx):
    c = CITY_BY_INDEX.get(int(idx or 0))
    return dict(c) if c else None


def parse_gnss_datetime(date_str, utc_str):
    ds = str(date_str or "").strip()
    ts = str(utc_str or "").strip()
    if len(ds) < 6 or len(ts) < 6:
        return None
    try:
        day = int(ds[0:2])
        month = int(ds[2:4])
        year = 2000 + int(ds[4:6])
        hh = int(ts[0:2])
        mm = int(ts[2:4])
        ss = int(ts[4:6])
        if year >= 2024 and 1 <= month <= 12 and 1 <= day <= 31:
            return (year, month, day, hh, mm, ss)
    except Exception:
        pass
    return None


def rsrp_to_csq(rsrp):
    if rsrp is None:
        return None
    r = float(rsrp)
    if r <= -140:
        return 0
    if r >= -60:
        return 31
    return max(0, min(31, int(round((r + 113.0) / 2.0))))


def sinr_raw_to_db(raw):
    if raw is None:
        return None
    v = float(raw)
    if v > 40.0:
        return round((v * 0.2) - 20.0, 1)
    return round(v, 1)
