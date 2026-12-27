"""Multilingual search intelligence, CJK normalization, alias resolution,
cover/derivative filtering, and dual-axis relevance scoring.

Ported and refined from open-audio-playlist-skill + MZBox v1 (1980-2025 5-region benchmark).
"""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Iterable
from urllib.parse import unquote, urlparse

from .models import QueryEntities, ScoreResult, Track

AUDIO_EXTENSIONS = (".mp3", ".m4a", ".aac", ".ogg", ".opus", ".flac", ".wav", ".weba", ".m3u8")

LATIN_DIACRITICS: dict[str, str] = {
    "á": "a", "à": "a", "â": "a", "ä": "a", "ã": "a", "å": "a",
    "é": "e", "è": "e", "ê": "e", "ë": "e",
    "í": "i", "ì": "i", "î": "i", "ï": "i",
    "ó": "o", "ò": "o", "ô": "o", "ö": "o", "õ": "o",
    "ú": "u", "ù": "u", "û": "u", "ü": "u",
    "ñ": "n", "ç": "c", "ý": "y", "ÿ": "y",
    "Á": "A", "À": "A", "Â": "A", "Ä": "A", "Ã": "A", "Å": "A",
    "É": "E", "È": "E", "Ê": "E", "Ë": "E",
    "Í": "I", "Ì": "I", "Î": "I", "Ï": "I",
    "Ó": "O", "Ò": "O", "Ô": "O", "Ö": "O", "Õ": "O",
    "Ú": "U", "Ù": "U", "Û": "U", "Ü": "U",
    "Ñ": "N", "Ç": "C",
}

TRAD_TO_SIMP_MAP: dict[str, str] = {
    "愛": "爱", "隊": "队", "飛": "飞", "從": "从", "讓": "让", "傷": "伤",
    "為": "为", "夢": "梦", "遠": "远", "屬": "属", "於": "于", "蘇": "苏",
    "吳": "吴", "陳": "陈", "張": "张", "劉": "刘", "黃": "黄", "楊": "杨",
    "趙": "赵", "孫": "孙", "鄭": "郑", "謝": "谢", "鄧": "邓", "許": "许",
    "韓": "韩", "馮": "冯", "葉": "叶", "盧": "卢", "蕭": "萧", "國": "国",
    "樂": "乐", "聲": "声", "風": "风", "雲": "云", "戀": "恋", "聽": "听",
    "說": "说", "誰": "谁", "這": "这", "裡": "里", "裏": "里", "麼": "么",
    "時": "时", "間": "间", "過": "过", "來": "来", "給": "给", "點": "点",
    "開": "开", "關": "关", "動": "动", "經": "经", "覺": "觉", "歡": "欢",
    "歲": "岁", "雙": "双", "獨": "独", "離": "离", "難": "难", "願": "愿",
    "擁": "拥", "淚": "泪", "紅": "红", "藍": "蓝", "綠": "绿", "燈": "灯",
    "閃": "闪", "燦": "灿", "爛": "烂", "遙": "遥", "遊": "游", "個": "个",
    "著": "着", "邊": "边", "無": "无", "盡": "尽", "頭": "头", "會": "会",
    "見": "见", "與": "与", "寫": "写", "畫": "画", "場": "场", "記": "记",
    "憶": "忆", "溫": "温", "總": "总", "對": "对", "錯": "错", "還": "还",
    "樣": "样", "氣": "气", "陽": "阳", "陰": "阴", "電": "电", "視": "视",
    "話": "话", "語": "语", "詩": "诗", "詞": "词", "調": "调", "專": "专",
    "輯": "辑", "選": "选", "紀": "纪", "純": "纯", "鋼": "钢", "華": "华",
    "龍": "龙", "鳳": "凤", "傳": "传", "東": "东", "萬": "万", "億": "亿",
    "隻": "只", "鳥": "鸟", "魚": "鱼", "馬": "马", "車": "车", "門": "门",
    "問": "问", "題": "题", "結": "结", "終": "终", "線": "线", "網": "网",
    "絡": "络", "銀": "银", "鐵": "铁", "鏡": "镜", "鐘": "钟", "長": "长",
    "親": "亲", "買": "买", "賣": "卖", "貝": "贝", "寶": "宝", "實": "实",
    "現": "现", "當": "当", "發": "发", "變": "变", "轉": "转", "輕": "轻",
    "載": "载", "運": "运", "達": "达", "進": "进", "連": "连", "遺": "遗",
    "顏": "颜", "飄": "飘", "飲": "饮", "飯": "饭", "驚": "惊", "體": "体",
    "鬧": "闹", "鬱": "郁", "鮮": "鲜", "鳴": "鸣", "麗": "丽", "齊": "齐",
    "齡": "龄", "傑": "杰", "倫": "伦", "榮": "荣", "學": "学", "鋒": "锋",
    "輝": "辉", "灑": "洒", "輪": "轮", "員": "员", "儀": "仪", "譚": "谭",
    "詠": "咏", "羅": "罗", "區": "区", "慣": "惯", "餘": "余", "灘": "滩",
    "劇": "剧", "殘": "残", "粵": "粤", "廣": "广", "島": "岛", "灣": "湾",
    "臺": "台", "檯": "台", "颱": "台", "歷": "历", "聖": "圣", "報": "报",
    "壞": "坏", "夠": "够", "奪": "夺", "奮": "奋", "寧": "宁", "寬": "宽",
    "尋": "寻", "導": "导", "將": "将", "層": "层", "嶺": "岭", "帥": "帅",
    "師": "师", "帶": "带", "幫": "帮", "幹": "干", "幾": "几", "廳": "厅",
    "彈": "弹", "強": "强", "錄": "录", "歸": "归", "徹": "彻", "應": "应",
    "懷": "怀", "態": "态", "戰": "战", "戲": "戏", "掃": "扫", "揚": "扬",
    "換": "换", "揮": "挥", "損": "损", "搖": "摇", "擊": "击", "據": "据",
    "擺": "摆", "斷": "断", "舊": "旧", "曉": "晓", "書": "书", "雜": "杂",
    "權": "权", "條": "条", "極": "极", "構": "构", "槍": "枪", "標": "标",
    "樹": "树", "橋": "桥", "機": "机", "橫": "横", "檔": "档", "檢": "检",
    "櫻": "樱", "毀": "毁", "畢": "毕", "漢": "汉", "決": "决", "沒": "没",
    "滅": "灭", "滾": "滚", "滿": "满", "漲": "涨", "漸": "渐", "潔": "洁",
    "潛": "潜", "潤": "润", "濃": "浓", "濕": "湿", "濟": "济", "濤": "涛",
    "濱": "滨", "災": "灾", "烏": "乌", "煙": "烟", "熱": "热", "燒": "烧",
    "營": "营", "燭": "烛", "爐": "炉", "爭": "争", "爺": "爷", "爾": "尔",
    "牆": "墙", "牽": "牵", "獅": "狮", "獎": "奖", "獵": "猎", "獸": "兽",
    "獻": "献", "環": "环", "瓊": "琼", "產": "产", "異": "异", "疊": "叠",
    "療": "疗", "癡": "痴", "監": "监", "盤": "盘", "眾": "众", "睜": "睁",
    "瞞": "瞒", "礦": "矿", "碼": "码", "確": "确", "礙": "碍", "礎": "础",
    "禮": "礼", "禪": "禅", "種": "种", "稱": "称", "穩": "稳", "積": "积",
    "穎": "颖", "窮": "穷", "窩": "窝", "競": "竞", "筆": "笔", "箏": "筝",
    "節": "节", "範": "范", "築": "筑", "簡": "简", "簫": "箫", "簽": "签",
    "籃": "篮", "籌": "筹", "籟": "籁", "籠": "笼", "約": "约", "納": "纳",
    "紙": "纸", "級": "级", "紛": "纷", "細": "细", "組": "组", "絕": "绝",
    "統": "统", "絲": "丝", "綜": "综", "維": "维", "綱": "纲", "綿": "绵",
    "緊": "紧", "緩": "缓", "編": "编", "緣": "缘", "縛": "缚", "縫": "缝",
    "縮": "缩", "縱": "纵", "績": "绩", "織": "织", "繞": "绕", "繪": "绘",
    "繼": "继", "續": "续", "纏": "缠", "纖": "纤", "罰": "罚", "罵": "骂",
    "罷": "罢", "義": "义", "習": "习", "翹": "翘", "聞": "闻", "聯": "联",
    "聰": "聪", "職": "职", "肅": "肃", "勝": "胜", "脈": "脉", "脫": "脱",
    "臉": "脸", "腳": "脚", "腦": "脑", "騰": "腾", "臟": "脏", "臨": "临",
    "興": "兴", "舉": "举", "艦": "舰", "艷": "艳", "豔": "艳", "藝": "艺",
    "莊": "庄", "萊": "莱", "蓮": "莲", "獲": "获", "蔥": "葱", "蒼": "苍",
    "蓋": "盖", "藥": "药", "蘆": "芦", "蘭": "兰", "處": "处", "虛": "虚",
    "號": "号", "虧": "亏", "蟲": "虫", "雖": "虽", "螢": "萤", "蟬": "蝉",
    "衛": "卫", "衝": "冲", "裝": "装", "補": "补", "製": "制", "複": "复",
    "襲": "袭", "規": "规", "覓": "觅", "覽": "览", "觀": "观", "觸": "触",
    "計": "计", "訊": "讯", "討": "讨", "訓": "训", "託": "托", "訪": "访",
    "設": "设", "訴": "诉", "詢": "询", "試": "试", "該": "该", "詳": "详",
    "誇": "夸", "誌": "志", "認": "认", "誕": "诞", "誘": "诱", "誠": "诚",
    "誤": "误", "課": "课", "談": "谈", "請": "请", "論": "论", "諦": "谛",
    "諧": "谐", "謎": "谜", "謙": "谦", "講": "讲", "謠": "谣", "謹": "谨",
    "證": "证", "識": "识", "譜": "谱", "譯": "译", "議": "议", "護": "护",
    "譽": "誉", "讀": "读", "讚": "赞", "豈": "岂", "豐": "丰", "貓": "猫",
    "貞": "贞", "負": "负", "財": "财", "貢": "贡", "貧": "贫", "貨": "货",
    "貫": "贯", "責": "责", "貴": "贵", "費": "费", "貼": "贴", "貿": "贸",
    "賀": "贺", "資": "资", "賞": "赏", "賢": "贤", "質": "质", "賴": "赖",
    "賺": "赚", "賽": "赛", "贈": "赠", "贊": "赞", "贏": "赢", "趕": "赶",
    "躍": "跃", "軀": "躯", "軌": "轨", "軍": "军", "軒": "轩", "軟": "软",
    "較": "较", "輔": "辅", "輛": "辆", "輩": "辈", "輸": "输", "轟": "轰",
    "辭": "辞", "辦": "办", "辨": "辩", "辯": "辩", "農": "农", "違": "违",
    "遜": "逊", "適": "适", "遲": "迟", "遷": "迁", "邁": "迈", "鄰": "邻",
    "醜": "丑", "醫": "医", "釋": "释", "針": "针", "釣": "钓", "鈴": "铃",
    "銅": "铜", "銘": "铭", "銳": "锐", "銷": "销", "錢": "钱", "錦": "锦",
    "鍵": "键", "鍾": "钟", "鎮": "镇", "鑑": "鉴", "鑽": "钻", "閉": "闭",
    "閒": "闲", "閣": "阁", "閱": "阅", "闆": "板", "闊": "阔", "陣": "阵",
    "陸": "陆", "階": "阶", "際": "际", "隨": "随", "險": "险", "隱": "隐",
    "雞": "鸡", "霧": "雾", "靈": "灵", "靜": "静", "韋": "韦", "韻": "韵",
    "響": "响", "頁": "页", "頂": "顶", "項": "项", "順": "顺", "須": "须",
    "預": "预", "領": "领", "頗": "颇", "頻": "频", "顆": "颗", "額": "额",
    "類": "类", "顧": "顾", "顯": "显", "飾": "饰", "飽": "饱", "餅": "饼",
    "養": "养", "館": "馆", "駐": "驻", "駕": "驾", "駿": "骏", "騎": "骑",
    "騙": "骗", "騷": "骚", "驅": "驱", "驕": "骄", "驗": "验", "驟": "骤",
    "髮": "发", "鬆": "松", "魯": "鲁", "鯨": "鲸", "鴉": "鸦", "鴨": "鸭",
    "鴻": "鸿", "鵝": "鹅", "鶴": "鹤", "鷹": "鹰", "鹽": "盐", "麥": "麦",
    "麵": "面", "黨": "党", "齋": "斋", "齒": "齿", "龐": "庞", "龔": "龚",
    "龜": "龟", "們": "们", "側": "侧", "兒": "儿", "兩": "两", "喚": "唤",
    "喬": "乔", "堅": "坚", "嫻": "娴", "尷": "尴", "後": "后", "復": "复",
    "捨": "舍", "敵": "敌", "楓": "枫", "業": "业", "氈": "毡", "羈": "羁",
    "蒨": "倩", "蔣": "蒋", "誡": "诫", "誼": "谊", "鏗": "铿", "闋": "阕",
    "頌": "颂", "餓": "饿", "亂": "乱", "亜": "亚", "亞": "亚", "伝": "传",
    "係": "系", "倉": "仓", "偉": "伟", "債": "债", "傾": "倾", "僕": "仆",
    "價": "价", "優": "优", "內": "内", "凍": "冻", "別": "别", "剛": "刚",
    "創": "创", "叄": "叁", "唄": "呗", "啟": "启", "啓": "启", "單": "单",
    "嗎": "吗", "噹": "当", "園": "园", "圓": "圆", "團": "团", "圧": "压",
    "壓": "压", "執": "执", "塵": "尘", "墻": "墙", "壇": "坛", "妝": "妆",
    "娛": "娱", "寵": "宠", "嵐": "岚", "帯": "带", "広": "广", "廚": "厨",
    "廢": "废", "弾": "弹", "恆": "恒", "恥": "耻", "恵": "惠", "悅": "悦",
    "慶": "庆", "慾": "欲", "憲": "宪", "戦": "战", "挿": "插", "掛": "挂",
    "摰": "挚", "摯": "挚", "撃": "击", "擇": "择", "攝": "摄", "數": "数",
    "昇": "升", "晩": "晚", "曖": "暧", "桜": "樱", "様": "样", "樓": "楼",
    "樺": "桦", "檸": "柠", "歩": "步", "殤": "殇", "殺": "杀", "気": "气",
    "涙": "泪", "渕": "渊", "淵": "渊", "減": "减", "渦": "涡", "湯": "汤",
    "満": "满", "漣": "涟", "濛": "蒙", "瀟": "潇", "瀬": "濑", "瀨": "濑",
    "灝": "灏", "煉": "炼", "煩": "烦", "熾": "炽", "燄": "焰", "獣": "兽",
    "継": "继", "続": "续", "綺": "绮", "緒": "绪", "膽": "胆", "茲": "兹",
    "薬": "药", "術": "术", "説": "说", "諾": "诺", "謂": "谓", "讃": "赞",
    "賓": "宾", "輓": "挽", "鄉": "乡", "釀": "酿", "銃": "铳", "鎖": "锁",
    "関": "关", "闘": "斗", "鬥": "斗", "隠": "隐", "駆": "驱", "鱗": "鳞",
    "鶯": "莺", "癒": "愈", "迴": "回", "註": "注", "唸": "念", "嚐": "尝",
    "勵": "励", "嚴": "严", "凱": "凯", "澤": "泽", "姍": "姗", "瑤": "瑶",
    "鈺": "钰", "鏈": "链",
}

_SIMP_TO_TRAD_PREFERRED: dict[str, str] = {
    "发": "發", "后": "後", "里": "裡", "台": "臺", "复": "復", "干": "幹",
    "只": "隻", "钟": "鐘", "余": "餘", "云": "雲", "松": "鬆", "范": "範",
    "历": "歷", "面": "麵", "乐": "樂", "爱": "愛", "国": "國", "华": "華",
    "风": "風", "梦": "夢", "听": "聽", "说": "說", "这": "這", "为": "為",
    "与": "與", "无": "無", "会": "會", "见": "見", "过": "過", "来": "來",
    "时": "時", "间": "間", "开": "開", "关": "關", "声": "聲", "恋": "戀",
    "泪": "淚", "飞": "飛", "远": "遠", "让": "讓", "伤": "傷", "难": "難",
    "离": "離", "独": "獨", "双": "雙", "欢": "歡", "岁": "歲", "红": "紅",
    "蓝": "藍", "绿": "綠", "灯": "燈", "闪": "閃", "边": "邊", "尽": "盡",
    "头": "頭", "写": "寫", "画": "畫", "场": "場", "记": "記", "忆": "憶",
    "温": "溫", "总": "總", "对": "對", "错": "錯", "还": "還", "样": "樣",
    "气": "氣", "阳": "陽", "阴": "陰", "电": "電", "视": "視", "话": "話",
    "语": "語", "诗": "詩", "词": "詞", "调": "調", "专": "專", "辑": "輯",
    "选": "選", "纪": "紀", "纯": "純", "钢": "鋼", "龙": "龍", "凤": "鳳",
    "传": "傳", "东": "東", "万": "萬", "亿": "億", "鸟": "鳥", "鱼": "魚",
    "马": "馬", "车": "車", "门": "門", "问": "問", "题": "題", "结": "結",
    "终": "終", "线": "線", "网": "網", "络": "絡", "银": "銀", "铁": "鐵",
    "镜": "鏡", "长": "長", "亲": "親", "买": "買", "卖": "賣", "贝": "貝",
    "宝": "寶", "实": "實", "现": "現", "当": "當", "变": "變", "转": "轉",
    "轻": "輕", "载": "載", "运": "運", "达": "達", "进": "進", "连": "連",
    "遗": "遺", "颜": "顏", "飘": "飄", "惊": "驚", "体": "體", "闹": "鬧",
    "鲜": "鮮", "鸣": "鳴", "丽": "麗", "齐": "齊", "龄": "齡", "杰": "傑",
    "伦": "倫", "荣": "榮", "学": "學", "锋": "鋒", "辉": "輝", "启": "啟",
    "压": "壓", "优": "優", "圣": "聖", "绝": "絕", "认": "認", "击": "擊",
    "继": "繼", "续": "續", "赞": "讚", "斗": "鬥", "隐": "隱", "驱": "驅",
}

SIMP_TO_TRAD_MAP: dict[str, str] = {}
for _t, _s in TRAD_TO_SIMP_MAP.items():
    SIMP_TO_TRAD_MAP.setdefault(_s, _t)
SIMP_TO_TRAD_MAP.update(_SIMP_TO_TRAD_PREFERRED)

_TRAD_TABLE = str.maketrans(TRAD_TO_SIMP_MAP)
_SIMP_TABLE = str.maketrans(SIMP_TO_TRAD_MAP)
_LATIN_TABLE = str.maketrans(LATIN_DIACRITICS)

CJK_GENRE_TO_RADIO_TAG: dict[str, str] = {
    "爵士": "jazz", "爵士乐": "jazz", "古典": "classical", "古典音乐": "classical",
    "摇滚": "rock", "流行": "pop", "民谣": "folk", "蓝调": "blues",
    "电子": "electronic", "电音": "electronic", "嘻哈": "hiphop", "说唱": "rap",
    "轻音乐": "ambient", "纯音乐": "instrumental", "钢琴": "piano", "钢琴曲": "piano",
    "乡村": "country", "金属": "metal", "独立": "indie", "原声": "soundtrack",
    "氛围": "ambient", "拉丁": "latin", "世界音乐": "world",
}

STOP_WORDS: set[str] = {
    "the", "and", "for", "with", "from", "of", "in", "on", "to", "by", "at", "a", "an",
    "el", "la", "los", "las", "de", "del", "al", "y", "con", "en", "un", "una",
    "mp3", "music", "song", "songs", "audio", "track", "free", "download", "official",
    "feat", "ft", "featuring", "vs",
}

BUILTIN_ARTIST_ALIAS_GROUPS: list[list[str]] = [
    # CN / HK / TW
    ["邓丽君", "鄧麗君", "Teresa Teng", "Deng Lijun"],
    ["周杰伦", "周杰倫", "Jay Chou"],
    ["陈奕迅", "陳奕迅", "Eason Chan"],
    ["张国荣", "張國榮", "Leslie Cheung"],
    ["张学友", "張學友", "Jacky Cheung"],
    ["刘德华", "劉德華", "Andy Lau"],
    ["王菲", "Faye Wong"],
    ["关正杰", "關正傑", "Michael Kwan"],
    ["叶丽仪", "葉麗儀", "Frances Yip"],
    ["林子祥", "George Lam"],
    ["谭咏麟", "譚詠麟", "Alan Tam"],
    ["梅艳芳", "梅艷芳", "Anita Mui"],
    ["许冠杰", "許冠傑", "Sam Hui"],
    ["郑少秋", "鄭少秋", "Adam Cheng"],
    ["陈百强", "陳百強", "Danny Chan"],
    ["李克勤", "Hacken Lee"],
    ["郑秀文", "鄭秀文", "Sammi Cheng"],
    ["容祖儿", "容祖兒", "Joey Yung"],
    ["杨千嬅", "楊千嬅", "Miriam Yeung"],
    ["古巨基", "Leo Ku"],
    ["侧田", "側田", "Justin Lo"],
    ["林俊杰", "林俊傑", "JJ Lin"],
    ["五月天", "Mayday"],
    ["孙燕姿", "孫燕姿", "Stefanie Sun"],
    ["梁静茹", "梁靜茹", "Fish Leong"],
    ["蔡依林", "Jolin Tsai"],
    ["薛之谦", "薛之謙", "Joker Xue"],
    ["陶喆", "David Tao"],
    ["莫文蔚", "Karen Mok"],
    ["蔡健雅", "Tanya Chua"],
    ["伍佰", "Wu Bai"],
    ["李宗盛", "Jonathan Lee"],
    ["罗大佑", "羅大佑", "Lo Ta-yu"],
    ["朴树", "朴樹", "Pu Shu"],
    ["许巍", "許巍", "Xu Wei"],
    ["毛不易", "Mao Buyi"],
    ["赵雷", "趙雷", "Zhao Lei"],
    ["小虎队", "小虎隊", "Little Tigers"],
    ["凤凰传奇", "鳳凰傳奇", "Phoenix Legend"],
    ["蔡琴", "Tsai Chin"],
    ["齐秦", "齊秦", "Chyi Chin"],
    ["张惠妹", "張惠妹", "A-Mei"],
    ["林忆莲", "林憶蓮", "Sandy Lam"],
    ["叶倩文", "葉蒨文", "Sally Yeh"],
    ["王力宏", "Leehom Wang"],
    ["周深", "Zhou Shen"],
    ["周柏豪", "Pakho Chau"],
    ["方皓玟", "Charmaine Fong"],
    ["李圣杰", "李聖傑", "Sam Lee"],
    # Japan
    ["嵐", "岚", "Arashi", "ARASHI"],
    ["サザンオールスターズ", "Southern All Stars"],
    ["B.B.クィーンズ", "B.B.Queens", "B.B.QUEENS"],
    ["もんた&ブラザーズ", "もんた＆ブラザーズ", "Monta & Brothers", "Monta and Brothers", "Monta Brothers"],
    ["久保田早紀", "久保田早纪", "Saki Kubota"],
    ["クリスタルキング", "Crystal King"],
    ["米米CLUB", "Kome Kome Club"],
    ["宇多田ヒカル", "宇多田光", "Hikaru Utada", "Utada Hikaru"],
    ["米津玄師", "米津玄师", "Kenshi Yonezu", "Yonezu Kenshi"],
    ["久石譲", "久石让", "Joe Hisaishi"],
    ["坂本龍一", "坂本龙一", "Ryuichi Sakamoto"],
    ["福山雅治", "Masaharu Fukuyama"],
    ["中島みゆき", "中岛美雪", "Miyuki Nakajima"],
    ["松任谷由実", "松任谷由实", "Yumi Matsutoya"],
    ["浜崎あゆみ", "滨崎步", "Ayumi Hamasaki"],
    ["安室奈美恵", "安室奈美惠", "Namie Amuro"],
    ["スピッツ", "Spitz"],
    ["星野源", "Gen Hoshino"],
    ["あいみょん", "Aimyon"],
    ["藤井風", "Fujii Kaze"],
    ["乃木坂46", "Nogizaka46"],
    ["椎名林檎", "Sheena Ringo"],
    ["小田和正", "Kazumasa Oda"],
    ["桑田佳祐", "Keisuke Kuwata"],
    ["山下達郎", "Tatsuro Yamashita"],
    ["竹内まりや", "Mariya Takeuchi"],
    ["松田聖子", "Seiko Matsuda"],
    ["中森明菜", "Akina Nakamori"],
    ["尾崎豊", "Yutaka Ozaki"],
    # Korea
    ["조용필", "Cho Yong Pil", "Cho Yong-pil"],
    ["서태지와 아이들", "Seo Taiji and Boys", "Seo Taiji", "Seotaiji and Boys", "Seotaiji", "徐太志和孩子们", "徐太志和孩子們", "徐太志"],
    ["변진섭", "Byeon Jin-seob", "Byun Jin Sub", "Byeon Jin Seob"],
    ["신승훈", "Shin Seung-hun", "Shin Seung Hun"],
    ["김현식", "Kim Hyun-sik", "Kim Hyun Sik"],
    ["조성모", "Jo Sung-mo", "Jo Sung Mo", "Cho Sung Mo", "曹诚模", "曹誠模"],
    ["김건모", "Kim Gun-mo", "Kim Gun Mo"],
    ["소녀시대", "Girls' Generation", "Girls Generation", "SNSD", "少女时代", "少女時代"],
    ["지코", "Zico", "ZICO"],
    ["아이유", "IU"],
    ["창모", "Changmo", "CHANGMO"],
    ["방탄소년단", "BTS"],
    ["블랙핑크", "BLACKPINK"],
    ["빅뱅", "BIGBANG"],
    ["엑소", "EXO"],
    ["트와이스", "TWICE"],
    ["뉴진스", "NewJeans"],
    ["아이브", "IVE"],
    ["에스파", "aespa"],
    ["세븐틴", "SEVENTEEN"],
    ["싸이", "PSY"],
    ["임영웅", "Lim Young-woong"],
    ["심수봉", "Sim Soo-bong"],
    ["이문세", "Lee Moon-sae"],
    ["김광석", "Kim Kwang-seok"],
    ["박효신", "Park Hyo-shin"],
    ["성시경", "Sung Si-kyung"],
    ["윤종신", "Yoon Jong-shin"],
    ["태연", "Taeyeon", "TAEYEON"],
    ["샤이니", "SHINee"],
    ["원더걸스", "Wonder Girls"],
    ["카라", "KARA"],
    # Classical & Global
    ["贝多芬", "貝多芬", "Ludwig van Beethoven", "Beethoven"],
    ["莫扎特", "莫札特", "Wolfgang Amadeus Mozart", "Mozart"],
    ["肖邦", "蕭邦", "Frédéric Chopin", "Frederic Chopin", "Chopin"],
    ["巴赫", "Johann Sebastian Bach", "Bach"],
    ["柴可夫斯基", "Tchaikovsky"],
    ["德彪西", "Claude Debussy", "Debussy"],
]

BUILTIN_TITLE_ALIAS_GROUPS: list[list[str]] = [
    ["夜に駆ける", "Yoru ni kakeru", "Racing into the Night", "Into The Night"],
    ["おどるポンポコリン", "Odoru Ponpokorin"],
    ["ダンシング・オールナイト", "Dancing All Night"],
    ["창밖의 여자", "Woman Outside the Window", "Changbakui Yeoja"],
    ["난 알아요", "I Know", "Nan Arayo", "我明白", "我知道"],
    ["아시나요", "Let me love", "Do You Know"],
    ["银河修理员", "銀河修理員", "Galactic Repairman"],
    ["陀飞轮", "陀飛輪", "Tourbillon"],
    ["俾面派对", "俾面派對", "Give Face Party"],
    ["月亮代表我的心", "The Moon Represents My Heart"],
    ["红莲华", "紅蓮華", "Gurenge"],
    ["樱坂", "桜坂", "Sakurazaka"],
]

BLOCKED_SPOKEN_HOSTS = (
    "voanews.com", "voachinese.com", "51voa.com", "tingvoa.com", "chinavoa.com",
    "voaenglish.com", "voaspecialenglish.com", "kekenet.com", "tingroom.com",
    "hujiang.com", "elllo.org", "eslpod.com", "englishclub.com",
    "dictionary.cambridge.org", "cambridge.org", "oxfordlearnersdictionaries.com",
    "merriam-webster.com", "collinsdictionary.com", "forvo.com", "howjsay.com",
    "wiktionary.org", "librivox.org", "npr.org", "ted.com", "c-span.org",
    "sermonaudio.com", "podcasts.apple.com", "anchor.fm", "podbean.com",
    "buzzsprout.com", "libsyn.com", "megaphone.fm",
    "audio-ssl.itunes.apple.com", "phobos.apple.com",
)

BLOCKED_SPOKEN_PATHS = (
    "/audiopreview", "/learningenglish/", "/special-english/", "/special_english/",
    "/voa-special/", "/voa-standard/", "/english-listening/",
    "/audiobook/", "/audiobooks/", "/podcast/", "/podcasts/",
    "/sermon/", "/sermons/", "/lecture/", "/lectures/",
    "/us_pron/", "/uk_pron/", "/pronunciation/", "/dictvoice",
)

UNPLAYABLE_WEB_HOSTS: set[str] = {
    "y.qq.com", "news.qq.com", "new.qq.com", "music.163.com", "kugou.com", "kuwo.cn",
    "musicbrainz.org", "last.fm", "discogs.com", "billboard.com", "officialcharts.com",
    "pitchfork.com", "variety.com", "britannica.com", "biography.com", "googletagmanager.com",
    "rollingstone.com", "allmusic.com", "genius.com", "azlyrics.com", "musixmatch.com",
    "baike.baidu.com", "zhidao.baidu.com", "jingyan.baidu.com", "tieba.baidu.com",
    "baijiahao.baidu.com", "pan.baidu.com", "pan.quark.cn", "zhihu.com", "douban.com",
    "weibo.com", "sina.com.cn", "sohu.com", "toutiao.com", "xiaohongshu.com", "douyin.com",
    "bilibili.com", "youtube.com", "youtu.be", "wikipedia.org", "spotify.com",
    "music.apple.com", "apple.com", "zdic.net", "hanyuguoxue.com", "iciba.com",
    "dictionary.cambridge.org", "merriam-webster.com", "collinsdictionary.com",
    "thefreedictionary.com", "antutu.com", "itmop.com", "ximalaya.com", "jiosaavn.com",
    "soundcloud.com", "bandcamp.com", "line.me", "music-tw.line.me", "deezer.com",
    "tidal.com", "shazam.com", "amazon.com", "amazon.co.jp", "imdb.com", "justwatch.com",
    "getsongbpm.com", "aha-music.com", "52pojie.cn", "naver.com", "blog.naver.com",
    "m.blog.naver.com", "tiktok.com", "facebook.com", "instagram.com", "twitter.com",
    "x.com", "reddit.com", "pinterest.com", "linkedin.com", "laredoute.co.uk", "elle.com",
    "forumotion.com", "kkbox.com", "joox.com", "mojim.com", "utamap.com", "uta-net.com",
    "j-lyric.net", "melon.com", "genie.co.kr", "bugs.co.kr", "vibe.naver.com",
    "namu.wiki", "tower.jp", "oricon.co.jp", "recochoku.jp", "mora.jp",
    "open.spotify.com", "play.google.com", "apps.apple.com",
    "youku.com", "v.youku.com", "v.qq.com", "iqiyi.com", "mgtv.com", "tudou.com",
    "acfun.cn", "dailymotion.com", "vimeo.com", "twitch.tv",
    "bing.com", "bing.net", "microsoft.com", "msn.com", "miit.gov.cn",
    "google.com", "baidu.com", "duckduckgo.com", "aliyundrive.com", "alipan.com",
}

GENERIC_ARTISTS: set[str] = {
    "", "unknown", "unknown artist", "internet archive", "internet archive contributor",
    "wikimedia commons", "various", "various artists", "va", "v.a.", "audius artist",
    "hearthis artist", "web", "music", "未知歌手", "群星", "公开网络", "公开音源",
    "纯音乐", "轻音乐",
}

EAST_ASIAN_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
HANZI_RE = re.compile(r"[\u4e00-\u9fff]")
KANA_RE = re.compile(r"[\u3040-\u30ff]")
HANGUL_RE = re.compile(r"[\uac00-\ud7af]")

EXPLICIT_SPOKEN_RE = re.compile(
    r"(?:\b(?:voa|voice\s+of\s+america|podcast|podcasts|audiobook|audiobooks|librivox|"
    r"speech|speeches|lecture|lectures|sermon|ted\s*talk|news|interview|pronunciation|"
    r"esl|ielts|toefl)\b|美国之音|慢速英语|常速英语|英语听力|英语新闻|播客|有声书|"
    r"有聲書|评书|相声|广播剧|脱口秀|访谈|讲座|公开课|朗读|朗诵|新闻)",
    re.I,
)

NON_MUSIC_TEXT_RE = re.compile(
    r"(?:\b(?:voa|v\.o\.a\.|voice\s+of\s+america|special\s+english|learning\s+english|"
    r"bbc\s+learning\s+english|esl\s*pod|ielts|toefl|ted\s*talks?|npr\s+news|podcast|"
    r"podcasts|audiobook|audiobooks|librivox|spoken\s+word|spoken\s+wikipedia|"
    r"pronunciation|dictation|cambridge\s+dictionary|oxford\s+(?:learner|english)?\s*dictionary|"
    r"merriam[\s-]webster|how\s+to\s+pronounce|sermon|sermons|lecture|lectures|"
    r"news\s+broadcast|english\s+lesson|listening\s+practice|oral\s+history|radio\s+drama|"
    r"old\s+time\s+radio)\b|美国之音|慢速英语|常速英语|英语听力|英语学习|英语新闻|播客|"
    r"有声书|有聲書|评书|相声|脱口秀|讲座|公开课|讲道|新闻联播|单词发音|词典)",
    re.I,
)

PRONUNCIATION_FILE_RE = re.compile(
    r"(?:\bll-q\d+\b|(?:^|[\s/_-])(?:en|zh|fr|de|es|ja|ko|ru|it|pt)(?:-[a-z]{2,4})?-[a-z0-9]{2,32}\.(?:ogg|oga|mp3|wav)$)",
    re.I,
)

STRICT_CATALOG_SPOKEN_RE = re.compile(
    r"\b(?:librivoxaudio|audio_bookspoetry|oldtimeradio|newsandpublicaffairs|audio_religion|"
    r"audio_tech|audio_foreign|radio_shows|podcasts|spoken|speech|speeches|interview|"
    r"talk\s*show|talk\s*radio|news|public\s+affairs|language\s+learning|education|"
    r"religion|politics|documentary)\b",
    re.I,
)

COVER_DERIVATIVE_RE = re.compile(
    r"(?:\b(?:cover|covered\s+by|karaoke|instrumental|tribute|remix|rmx|bootleg|mashup|"
    r"nightcore|sped\s*up|slowed|reverb|8-?bit|chiptune|backing\s*track|off\s*vocal|"
    r"minus\s*one|type\s*beat|lo-?fi\s*(?:ver|version|beat|remix)|"
    r"piano\s*(?:cover|ver|version|solo|arr)|guitar\s*(?:cover|ver|version|fingerstyle)|"
    r"fingerstyle|acoustic\s*(?:cover|ver|version)|violin\s*cover|flute\s*cover|"
    r"ukulele\s*(?:cover|ver|version)|kalimba|music\s*box|orchestra\s*cover|vocal\s*cover|"
    r"drum\s*cover|bass\s*cover|sax(?:ophone)?\s*cover|parody|ringtone|snippet|teaser|"
    r"preview|made\s+famous\s+by|in\s+the\s+style\s+of|originally\s+performed\s+by|"
    r"no\s+guide\s+melody|learns\s+to\s+sing|grezmix|club\s+mix|dub\s+mix|electro\s+mix|"
    r"dj\s+mix|megamix|extended\s+mix|up\s+mix|house\s+mix|trance\s+mix|techno\s+mix|"
    r"vip\s+mix|rework|flip)\b|翻唱|伴奏|纯音乐版|纯音乐|卡拉ok|カラオケ|ガイド無し|"
    r"原曲歌手|钢琴版|吉他版|八音盒|铃声|试听版|片段|鬼畜|恶搞|串烧|dj版|电音版|慢摇)",
    re.I,
)

EXPLICIT_DERIVATIVE_QUERY_RE = re.compile(
    r"(?:\b(?:cover|remix|rmx|karaoke|instrumental|acoustic|piano|guitar|lofi|lo-fi|"
    r"nightcore|slowed|sped\s*up|tribute|dj|mix|mashup|bootleg|8-?bit|ringtone|live|"
    r"concert|symphony|concerto|opera|medley)\b|翻唱|伴奏|纯音乐|卡拉ok|カラオケ|"
    r"钢琴|吉他|铃声|现场|演唱会|交响|串烧)",
    re.I,
)

KARAOKE_PUBLISHER_RE = re.compile(
    r"(?:\buta-?cha-?oh\b|\bkarafun\b|\bstingray\s+karaoke\b|\bsing\s+king\b|"
    r"\bzoom\s+karaoke\b|\bkaraoke\s+version\b|코케|ガイド無し|カラオケ|原曲歌手|[+-]\d\s*key)",
    re.I,
)


def to_simplified_cjk(text: str) -> str:
    return str(text or "").translate(_TRAD_TABLE)


def to_traditional_cjk(text: str) -> str:
    return str(text or "").translate(_SIMP_TABLE)


def cjk_script_variants(text: str) -> list[str]:
    trimmed = str(text or "").strip()
    if not trimmed:
        return []
    if not HANZI_RE.search(trimmed):
        return [trimmed]
    out: list[str] = []
    for v in (to_simplified_cjk(trimmed), to_traditional_cjk(trimmed), trimmed):
        if v and v not in out:
            out.append(v)
    return out


def fold_latin_and_clean_connectors(text: str) -> str:
    s = to_simplified_cjk(str(text or "")).translate(_LATIN_TABLE)
    s = re.sub(r"\b(?:and|featuring|feat|ft|with|vs)\b\.?", " ", s, flags=re.I)
    s = s.replace("&", " ")
    return re.sub(r"\s+", " ", s).strip()


def clean_track_title(raw: str) -> str:
    s = str(raw or "")
    s = re.sub(r"\.(?:mp3|m4a|flac|ogg|opus|wav|aac)$", "", s, flags=re.I)
    s = re.sub(
        r"\s*[\(\[（【][^)\]）】]*(?:official|hd|hq|audio|lyrics|remastered|live)[^)\]）】]*[\)\]）】]",
        "",
        s,
        flags=re.I,
    )
    return re.sub(r"\s+", " ", s).strip()


def normalize_for_match(raw: str) -> str:
    s = to_simplified_cjk(str(raw or "")).translate(_LATIN_TABLE)
    s = re.sub(r"\b(?:and|featuring|feat|ft|with|vs)\b\.?", " ", s, flags=re.I)
    s = s.replace("&", " ")
    # Strip possessive apostrophes ("Girls' Generation" -> "Girls Generation") without merging "Beyon'd"
    s = re.sub(r"(?<=\w)['’](?=\s|$)", "", s)
    s = s.lower()
    s = re.sub(r"[^\w\s]+", " ", s)
    s = s.replace("_", " ")
    return re.sub(r"\s+", " ", s).strip()


def smart_tokenize(text: str) -> list[str]:
    norm = normalize_for_match(text)
    if not norm:
        return []
    out: list[str] = []
    for tok in norm.split():
        if tok in STOP_WORDS:
            continue
        if EAST_ASIAN_RE.search(tok):
            if len(tok) >= 1:
                out.append(tok)
        elif len(tok) >= 2:
            out.append(tok)
    return out


def contains_term_strict(haystack_norm: str, raw_term: str) -> bool:
    t = normalize_for_match(raw_term)
    if not t:
        return False
    if re.fullmatch(r"[a-z0-9\s]+", t):
        return bool(re.search(rf"(?:^|[^a-z0-9]){re.escape(t)}(?:$|[^a-z0-9])", haystack_norm))
    return t in haystack_norm


def canonical_audio_url(raw: str) -> str:
    trimmed = str(raw or "").strip()
    if not trimmed:
        return ""
    try:
        u = urlparse(trimmed)
        clean = u._replace(fragment="").geturl()
        decoded = unquote(clean)
        return re.sub(r"(?<!:)/{2,}", "/", decoded)
    except Exception:
        return trimmed


def slugify(raw: str) -> str:
    s = re.sub(r"[^\w]+", "-", str(raw or "").strip().lower()).strip("-")[:64]
    return s or "playlist"


def sanitize_filename(raw: str, fallback: str = "playlist.m3u8") -> str:
    base = str(raw or "").strip().split("/")[-1].split("\\")[-1]
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "-", base)
    cleaned = re.sub(r"\s+", "-", cleaned).lstrip(".")
    cleaned = re.sub(r"-+", "-", cleaned).strip("-")[:120]
    if not cleaned:
        return fallback
    return cleaned if re.search(r"\.m3u8?$", cleaned, re.I) else f"{cleaned}.m3u8"


def is_unplayable_web_host(raw_url: str) -> bool:
    try:
        host = (urlparse(str(raw_url)).hostname or "").lower()
        if not host:
            return True
        return any(host == b or host.endswith(f".{b}") for b in UNPLAYABLE_WEB_HOSTS)
    except Exception:
        return True


def query_requests_spoken_word(query: str) -> bool:
    return bool(EXPLICIT_SPOKEN_RE.search(to_simplified_cjk(query)))


def is_blocked_spoken_url(raw_url: str) -> bool:
    try:
        u = urlparse(str(raw_url))
        host = (u.hostname or "").lower()
        pathname = (u.path or "").lower()
        if host.startswith("cdns-preview-") and host.endswith(".dzcdn.net"):
            return True
        if any(host == b or host.endswith(f".{b}") for b in BLOCKED_SPOKEN_HOSTS):
            return True
        if any(frag in pathname for frag in BLOCKED_SPOKEN_PATHS):
            return True
        return False
    except Exception:
        return False


def is_non_music_track(
    track: Track,
    *,
    user_query: str = "",
    extra_metadata: Iterable[str] = (),
) -> bool:
    if query_requests_spoken_word(user_query):
        return False
    if is_blocked_spoken_url(track.audio_url):
        return True
    if track.source_page_url and is_blocked_spoken_url(track.source_page_url):
        return True

    decoded_url = unquote(track.audio_url or "")
    combined = to_simplified_cjk(
        " ".join(
            x
            for x in [track.title, track.artist, track.album, track.genre, decoded_url, *extra_metadata]
            if x
        )
    )
    if NON_MUSIC_TEXT_RE.search(combined) or NON_MUSIC_TEXT_RE.search(combined.replace("_", " ")):
        return True
    if PRONUNCIATION_FILE_RE.search(combined):
        return True

    dur_min = (track.duration_ms / 60000.0) if track.duration_ms else 0.0
    size_bytes = track.file_size_bytes or 0
    if (dur_min >= 45 or size_bytes >= 100 * 1024 * 1024) and re.search(
        r"(?:\b(?:show\s*#?\d+|episode\s*#?\d+|broadcast|radio\s*show)\b|电台节目|广播录播)",
        f"{track.title} {decoded_url}",
        re.I,
    ):
        return True

    src = (track.source_name or "").lower()
    if any(k in src for k in ("internet archive", "wikimedia", "radio browser")):
        cat_meta = " ".join(x for x in [track.artist, track.genre, track.album, *extra_metadata] if x)
        if STRICT_CATALOG_SPOKEN_RE.search(cat_meta):
            return True
    return False


def is_karaoke_or_tribute_metadata(text: str) -> bool:
    return bool(KARAOKE_PUBLISHER_RE.search(str(text or "")))


def query_allows_derivative(user_query: str) -> bool:
    return bool(EXPLICIT_DERIVATIVE_QUERY_RE.search(str(user_query or "")))


def is_cover_or_derivative_track(track: Track, *, user_query: str = "") -> bool:
    if query_allows_derivative(user_query):
        return False
    decoded_url = unquote(track.audio_url or "")
    combined = f"{track.title} {track.artist} {track.album} {decoded_url}".replace("_", " ")
    if COVER_DERIVATIVE_RE.search(combined) or KARAOKE_PUBLISHER_RE.search(combined):
        return True
    if re.search(r"(?:\[[^\]]*\bdemo\b[^\]]*\]|\bsax\s*\.?\s*$|\bdj\b[^)\]]*\bmix\b)", (track.title or "").replace("_", " "), re.I):
        return True
    if not re.search(r"\bvs\.?\b", user_query, re.I) and re.search(r"\bvs\.?\b", track.title or "", re.I):
        return True
    return False


def lookup_builtin_artist_aliases(text: str) -> list[str]:
    raw = str(text or "").strip()
    if not raw:
        return []
    norm = normalize_for_match(raw)
    simp = to_simplified_cjk(raw).lower()
    out: list[str] = []
    seen: set[str] = set()
    for group in BUILTIN_ARTIST_ALIAS_GROUPS:
        matched = False
        for alias in group:
            a_norm = normalize_for_match(alias)
            a_simp = to_simplified_cjk(alias).lower()
            if not a_norm:
                continue
            if (
                norm == a_norm
                or simp == a_simp
                or (len(a_norm) >= 2 and contains_term_strict(norm, a_norm))
                or (len(a_simp) == 1 and HANZI_RE.search(a_simp) and (simp == a_simp or simp.startswith(f"{a_simp} ")))
            ):
                matched = True
                break
        if matched:
            for alias in group:
                if alias.lower() != raw.lower() and alias.lower() not in seen:
                    seen.add(alias.lower())
                    out.append(alias)
    return out


def lookup_builtin_title_aliases(text: str) -> list[str]:
    raw = str(text or "").strip()
    if not raw:
        return []
    norm = normalize_for_match(raw)
    out: list[str] = []
    seen: set[str] = set()
    for group in BUILTIN_TITLE_ALIAS_GROUPS:
        if any(contains_term_strict(norm, t) for t in group):
            for t in group:
                if not contains_term_strict(norm, t) and t.lower() not in seen:
                    seen.add(t.lower())
                    out.append(t)
    return out


def normalize_uploader_track(track: Track, *, user_query: str = "") -> Track:
    raw_title = (track.title or "").strip()
    raw_artist = (track.artist or "").strip()
    if not raw_title or is_cover_or_derivative_track(track, user_query=user_query):
        return track

    src = (track.source_name or "").lower()
    if not any(h in src for h in ("hearthis", "audius", "archive", "seed catalog", "wikimedia")):
        return track

    raw_artist_norm = normalize_for_match(raw_artist)
    query_norm = normalize_for_match(user_query)
    query_aliases = lookup_builtin_artist_aliases(user_query)

    # Never overwrite an artist that already matches the queried artist!
    if (
        raw_artist_norm
        and raw_artist_norm not in GENERIC_ARTISTS
        and (
            contains_term_strict(query_norm, raw_artist_norm)
            or any(contains_term_strict(raw_artist_norm, a) for a in query_aliases)
        )
    ):
        return track

    # Pattern 1: [MV] ZICO(지코) _ Any song(아무노래)
    mv_match = re.match(r"^\[(?:MV|Audio|Official)\]\s*([^_\-–—]{2,40})\s*[_-]\s*(.+)$", raw_title, re.I)
    if mv_match:
        return replace(track, artist=mv_match.group(1).strip(), title=mv_match.group(2).strip(), uploader=raw_artist)

    # Pattern 2: Artist - Song Title (uploader handle in artist field)
    dash_match = re.match(r"^([^–—\-]{2,45})\s+[-–—]\s+(.{2,})$", raw_title)
    if dash_match:
        left, right = dash_match.group(1).strip(), dash_match.group(2).strip()
        left_norm, right_norm = normalize_for_match(left), normalize_for_match(right)
        left_matches_q = (
            len(left_norm) >= 2
            and not left_norm.isdigit()
            and (
                contains_term_strict(query_norm, left_norm)
                or any(contains_term_strict(left_norm, a) for a in query_aliases)
            )
        )
        right_looks_artist = len(right_norm) >= 2 and (
            any(contains_term_strict(right_norm, a) for a in query_aliases)
            or (bool(raw_artist_norm) and contains_term_strict(right_norm, raw_artist_norm))
        )
        left_other_feat = bool(
            re.search(r"\b(?:feat|ft|featuring)\b", left, re.I)
            and raw_artist_norm
            and contains_term_strict(left_norm, raw_artist_norm)
        )
        artist_diff = (
            not raw_artist_norm
            or raw_artist_norm in GENERIC_ARTISTS
            or (not contains_term_strict(raw_artist_norm, left_norm) and left_matches_q)
        )
        if artist_diff and not left_other_feat and left_matches_q and not right_looks_artist:
            return replace(track, artist=left, title=right, uploader=raw_artist)
        if right_looks_artist and left_matches_q and (
            not raw_artist_norm or raw_artist_norm in GENERIC_ARTISTS or not contains_term_strict(raw_artist_norm, right_norm)
        ):
            return replace(track, artist=right, title=left, uploader=raw_artist)

    # Pattern 3: Title / Artist or Title _ Artist (e.g. Korean Archive uploads `15.창밖의 여자 / 조용필`)
    trail_match = re.match(r"^(.{2,}?)\s*[/|_]\s*([^/|_]{1,40})$", raw_title)
    if trail_match:
        song_part, art_part = trail_match.group(1).strip(), trail_match.group(2).strip()
        art_norm = normalize_for_match(art_part)
        art_matches_q = (
            len(art_norm) >= 1
            and not art_norm.isdigit()
            and (
                contains_term_strict(query_norm, art_norm)
                or any(contains_term_strict(art_norm, a) for a in query_aliases)
            )
        )
        if art_matches_q and (not raw_artist_norm or not contains_term_strict(raw_artist_norm, art_norm)):
            return replace(track, artist=art_part, title=song_part, uploader=raw_artist)

    return track


def parse_query_entities(raw_query: str, intent: str = "song") -> QueryEntities:
    cleaned = re.sub(r"\s+", " ", str(raw_query or "").strip())
    builtin_artists = lookup_builtin_artist_aliases(cleaned)
    builtin_titles = lookup_builtin_title_aliases(cleaned)

    if intent == "artist":
        collab = [
            p.strip()
            for p in re.split(r"\s+(?:and|featuring|feat\.?|ft\.?|&|x)\s+", cleaned, flags=re.I)
            if len(p.strip()) >= 2
        ]
        return QueryEntities(
            intent="artist",
            raw_query=cleaned,
            detected_artist=cleaned,
            collab_artists=collab if len(collab) >= 2 else [],
            artist_aliases=builtin_artists,
        )

    detected_artist = ""
    remainder = ""
    artist_split_ambiguous = False
    q_low = to_simplified_cjk(cleaned).lower()

    for group in BUILTIN_ARTIST_ALIAS_GROUPS:
        for name in group:
            n_low = to_simplified_cjk(name).lower()
            if q_low.startswith(f"{n_low} ") and len(q_low) > len(n_low) + 1:
                if len(name) > len(detected_artist):
                    detected_artist = cleaned[: len(name)].strip()
                    remainder = cleaned[len(name) :].strip()

    if not detected_artist:
        cm = re.match(
            r"^(.+?\s+(?:and|featuring|feat\.?|ft\.?)\s+[A-Z][\w'.-]+(?:\s+[A-Z][\w'.-]+)?)\s+(.+)$",
            cleaned,
        )
        if cm:
            detected_artist, remainder = cm.group(1).strip(), cm.group(2).strip()

    if not detected_artist:
        sep = re.match(r"^(.+?)\s+[-–—]\s+(.+)$", cleaned)
        if sep and len(sep.group(1).strip()) >= 2 and len(sep.group(2).strip()) >= 2:
            detected_artist, remainder = sep.group(1).strip(), sep.group(2).strip()

    if not detected_artist:
        words = cleaned.split()
        if len(words) == 2:
            detected_artist, remainder = words[0], words[1]
        elif len(words) >= 3:
            if words[0].lower() == words[1].lower():
                if intent == "album" and words[0].lower() == "beyond":
                    detected_artist = words[0]
                    remainder = " ".join(words[1:])
                elif len(words[0]) <= 5 and len(words) >= 4:
                    detected_artist = f"{words[0]} {words[1]}"
                    remainder = " ".join(words[2:])
                else:
                    detected_artist = words[0]
                    remainder = " ".join(words[1:])
            elif len(words) >= 4 and words[0].lower() == words[2].lower() and words[1].lower() == words[3].lower():
                detected_artist = f"{words[0]} {words[1]}"
                remainder = " ".join(words[2:])
            elif re.fullmatch(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+", words[0]):
                if words[0].endswith(("와", "과")):
                    detected_artist = f"{words[0]} {words[1]}"
                    remainder = " ".join(words[2:])
                else:
                    detected_artist = words[0]
                    remainder = " ".join(words[1:])
            elif (
                re.fullmatch(r"[A-Za-z0-9.'-]+", words[0])
                and re.fullmatch(r"[A-Za-z0-9.'-]+", words[1])
                and EAST_ASIAN_RE.search(words[2])
            ):
                detected_artist = f"{words[0]} {words[1]}"
                remainder = " ".join(words[2:])
            elif re.fullmatch(r"(?:the|a|an|la|el|los|las|le|les|dear|dr\.?|mr\.?|mrs\.?|ms\.?|dj|mc|lil|big)", words[0], re.I):
                if words[0].lower() == "la" and len(words) >= 6 and "banda" in " ".join(words[:5]).lower():
                    detected_artist = " ".join(words[:5])
                    remainder = " ".join(words[5:])
                else:
                    detected_artist = f"{words[0]} {words[1]}"
                    remainder = " ".join(words[2:])
            else:
                artist_split_ambiguous = True
                detected_artist = f"{words[0]} {words[1]}"
                remainder = " ".join(words[2:])

    collab = [
        p.strip()
        for p in re.split(r"\s+(?:and|featuring|feat\.?|ft\.?|&|x)\s+", detected_artist, flags=re.I)
        if len(p.strip()) >= 2
    ]

    all_aliases: list[str] = []
    for a in [*builtin_artists, *(lookup_builtin_artist_aliases(detected_artist) if detected_artist else [])]:
        if a not in all_aliases:
            all_aliases.append(a)

    return QueryEntities(
        intent=intent,
        raw_query=cleaned,
        detected_artist=detected_artist,
        artist_split_ambiguous=artist_split_ambiguous,
        collab_artists=collab if len(collab) >= 2 else [],
        detected_title=remainder if intent == "song" else "",
        detected_album=remainder if intent == "album" else "",
        artist_aliases=all_aliases,
        title_aliases=builtin_titles,
    )


def _is_concrete_other_artist(track_artist: str, artist_needles: list[str]) -> bool:
    a_norm = normalize_for_match(track_artist)
    if not a_norm or a_norm in GENERIC_ARTISTS:
        return False
    if re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", (track_artist or "").strip(), re.I):
        return False
    return not any(contains_term_strict(a_norm, n) for n in artist_needles)


def _title_has_other_artist_prefix(track_title: str, artist_needles: list[str]) -> bool:
    m = re.match(r"^([^–—\-]{2,35})\s*[-–—]\s*\S", (track_title or "").strip())
    if not m:
        return False
    prefix = normalize_for_match(m.group(1))
    if not prefix or prefix.isdigit() or prefix in GENERIC_ARTISTS:
        return False
    return not any(contains_term_strict(prefix, n) for n in artist_needles)


def score_track_for_intent(
    track: Track,
    *,
    query: str,
    intent: str = "song",
    detected_artist: str = "",
    artist_split_ambiguous: bool = False,
    collab_artists: Iterable[str] = (),
    detected_title: str = "",
    detected_album: str = "",
    aliases: Iterable[str] = (),
    title_aliases: Iterable[str] = (),
    expanded_track_titles: Iterable[str] = (),
    allow_previews: bool = False,
    allow_covers: bool = False,
) -> ScoreResult:
    reasons: list[str] = []
    if is_non_music_track(track, user_query=query):
        return ScoreResult(False, 0, 0, 0, ["non_music"])
    if not track.is_radio and not allow_covers and is_cover_or_derivative_track(track, user_query=query):
        return ScoreResult(False, 0, 0, 0, ["cover_or_derivative"])

    if not track.is_radio and not allow_previews:
        if track.duration_ms and 0 < track.duration_ms < 60_000:
            return ScoreResult(False, 0, 10, 0, ["short_duration"])
        if track.file_size_bytes and 0 < track.file_size_bytes < 650_000:
            return ScoreResult(False, 0, 10, 0, ["tiny_file"])
        if intent == "song" and track.duration_ms and track.duration_ms > 15 * 60_000 and not query_allows_derivative(query):
            return ScoreResult(False, 0, 20, 0, ["oversized_lp_or_mix"])

    decoded_url = unquote(track.audio_url or "")
    decoded_page = unquote(track.source_page_url or "")
    title_norm = normalize_for_match(track.title)
    artist_norm = normalize_for_match(track.artist)
    album_norm = normalize_for_match(track.album)
    url_norm = normalize_for_match(decoded_url)
    page_norm = normalize_for_match(decoded_page)
    extra_norm = normalize_for_match(track.archive_context or "")

    ta_hay = f"{title_norm} {artist_norm}"
    title_check_hay = f"{title_norm} {url_norm}"
    full_hay = f"{title_norm} {artist_norm} {album_norm} {url_norm} {page_norm} {extra_norm}"

    if intent in ("radio", "genre"):
        q_tokens = smart_tokenize(query)
        hits = sum(1 for t in q_tokens if contains_term_strict(full_hay, t))
        rel = 75 + hits * 10 if track.is_radio else min(100, 45 + hits * 20)
        return ScoreResult(True, rel, 80, rel * 10, reasons)

    artist_needles: list[str] = []
    for raw_a in (detected_artist, *collab_artists, *aliases):
        n = normalize_for_match(raw_a)
        if n and (len(n) >= 2 or EAST_ASIAN_RE.search(n)) and n not in artist_needles:
            artist_needles.append(n)
    for an in list(artist_needles):
        m = re.search(r"(?:^|\s)(banda\s+el\s+\w+)", an, re.I)
        if m and m.group(1) not in artist_needles:
            artist_needles.append(m.group(1))

    artist_in_artist = any(contains_term_strict(artist_norm, n) for n in artist_needles)
    artist_in_title = any(contains_term_strict(title_norm, n) for n in artist_needles)
    artist_in_folder = any(contains_term_strict(f"{album_norm} {url_norm} {page_norm} {extra_norm}", n) for n in artist_needles)
    concrete_other = bool(artist_needles) and _is_concrete_other_artist(track.artist, artist_needles)
    other_prefix = bool(artist_needles) and not artist_in_title and _title_has_other_artist_prefix(track.title, artist_needles)

    relevance = 0
    accepted = False

    if intent == "artist":
        if artist_in_artist:
            relevance, accepted = 96, True
            reasons.append("artist_exact")
        elif artist_in_title and not concrete_other:
            relevance, accepted = 82, True
            reasons.append("artist_in_title")
        elif artist_in_folder and not concrete_other and not other_prefix:
            relevance, accepted = 68, True
            reasons.append("artist_in_folder_clean")
        else:
            return ScoreResult(False, 10, 50, 0, ["wrong_artist" if (concrete_other or other_prefix) else "artist_not_matched"])

    elif intent == "album":
        album_target = normalize_for_match(detected_album)
        album_toks = smart_tokenize(detected_album)
        album_matched = (
            (len(album_target) >= 2 and contains_term_strict(full_hay, album_target))
            or (len(album_toks) >= 2 and all(contains_term_strict(full_hay, t) for t in album_toks))
        )
        expanded_hit = any(
            len(normalize_for_match(et)) >= 2 and contains_term_strict(title_norm, et)
            for et in expanded_track_titles
        )
        artist_matched = (
            artist_in_artist
            or (artist_in_title and not concrete_other)
            or (artist_in_folder and not concrete_other and not other_prefix)
        )
        if concrete_other and not artist_in_artist:
            return ScoreResult(False, 0, 50, 0, ["wrong_artist_for_album"])
        if artist_matched and (album_matched or expanded_hit):
            relevance = 98 if artist_in_artist else 86
            accepted = True
            reasons.append("album_and_artist_matched" if album_matched else "album_tracklist_matched")
        elif artist_matched:
            relevance = 82 if artist_in_artist else 68
            accepted = True
            reasons.append("album_artist_catalog_matched")
        else:
            return ScoreResult(False, 0, 50, 0, ["album_not_matched"])

    else:
        q_tokens = smart_tokenize(query)
        title_tokens = smart_tokenize(detected_title)
        artist_tokens = smart_tokenize(detected_artist)

        clean_title = normalize_for_match(detected_title)
        title_raw_words = clean_title.split()
        title_matched = False
        if clean_title and contains_term_strict(title_check_hay, clean_title):
            title_matched = True
        elif len(title_tokens) >= 2 and all(contains_term_strict(title_check_hay, t) for t in title_tokens):
            title_matched = True
        elif len(title_raw_words) == 1 and len(title_tokens) == 1 and contains_term_strict(title_check_hay, title_tokens[0]):
            title_matched = True
        else:
            for ta in title_aliases:
                tan = normalize_for_match(ta)
                if not tan:
                    continue
                if contains_term_strict(title_check_hay, tan):
                    title_matched = True
                    break
                toks = smart_tokenize(ta)
                if len(toks) >= 2 and all(contains_term_strict(title_check_hay, t) for t in toks):
                    title_matched = True
                    break

        has_dup_artist_word = len(artist_tokens) >= 2 and len(set(artist_tokens)) < len(artist_tokens)
        artist_matched = (
            artist_in_artist
            or artist_in_title
            or artist_in_folder
            or (not has_dup_artist_word and bool(artist_tokens) and all(contains_term_strict(full_hay, t) for t in artist_tokens))
        )

        # Full-query cross-script alias check (must include at least 1 non-artist title token)
        full_query_alias_hit = False
        artist_alias_set = set(artist_needles)
        for raw_alias in (*aliases, *title_aliases):
            a_norm = normalize_for_match(raw_alias)
            if len(a_norm) < 4 or a_norm in artist_alias_set:
                continue
            a_toks = smart_tokenize(raw_alias)
            if len(a_toks) < 2:
                continue
            non_art = [t for t in a_toks if not any(contains_term_strict(an, t) for an in artist_needles)]
            if not non_art:
                continue
            if all(contains_term_strict(title_check_hay, t) for t in non_art) and (
                contains_term_strict(full_hay, a_norm) or all(contains_term_strict(ta_hay, t) for t in a_toks)
            ):
                full_query_alias_hit = True
                break

        q_norm_full = normalize_for_match(query)
        track_own_hay = f"{title_norm} {artist_norm} {url_norm}"
        all_query_tokens_hit = len(q_tokens) >= 2 and all(contains_term_strict(track_own_hay, t) for t in q_tokens)
        artist_is_prefix = (
            artist_split_ambiguous
            and len(artist_norm) >= 2
            and (q_norm_full.startswith(f"{artist_norm} ") or contains_term_strict(q_norm_full, artist_norm))
        )
        eff_concrete_other = concrete_other and not artist_is_prefix

        # Mixed CJK + ASCII song guard
        cjk_toks = [t for t in q_tokens if EAST_ASIAN_RE.search(t)]
        ascii_toks = [t for t in q_tokens if re.fullmatch(r"[a-z0-9]+", t)]
        if cjk_toks and ascii_toks:
            if (
                not any(contains_term_strict(full_hay, t) for t in cjk_toks)
                and not any(contains_term_strict(ta_hay, ta) for ta in title_aliases)
                and not full_query_alias_hit
            ):
                return ScoreResult(False, 25, 50, 0, ["mixed_cjk_title_missed"])

        if eff_concrete_other and not artist_in_title and not artist_in_folder and not all_query_tokens_hit:
            return ScoreResult(False, 15, 50, 0, ["wrong_artist_for_song"])

        if title_matched and artist_matched and not eff_concrete_other:
            relevance, accepted = 96, True
            reasons.append("song_and_artist_matched")
        elif all_query_tokens_hit and not eff_concrete_other and (artist_matched or artist_is_prefix or not concrete_other):
            relevance, accepted = 92, True
            reasons.append("all_query_tokens_matched")
        elif full_query_alias_hit and not eff_concrete_other:
            relevance, accepted = 88, True
            reasons.append("cross_script_alias_matched")
        elif title_matched and not artist_needles:
            relevance, accepted = 84, True
            reasons.append("title_only_query_matched")
        else:
            return ScoreResult(False, 20, 50, 0, ["song_relevance_failed"])

    if artist_in_artist:
        relevance += 4
    if detected_title and contains_term_strict(title_norm, detected_title):
        relevance += 4

    reliability = 65
    if track.verified_playable:
        reliability += 12
    size_bytes = track.file_size_bytes or 0
    if size_bytes > 0:
        mb = size_bytes / (1024 * 1024)
        if 1.5 <= mb <= 18:
            reliability += 15
        elif 18 < mb <= 65:
            reliability += 10
        elif 0.8 <= mb < 1.5:
            reliability += 4
    if track.duration_ms:
        if 90_000 <= track.duration_ms <= 600_000:
            reliability += 8
        elif track.duration_ms > 900_000:
            reliability -= 18

    low_url = f"{track.audio_url} {track.content_type or ''}".lower()
    fmt_bonus = 10 if ".flac" in low_url else (6 if (".m4a" in low_url or ".aac" in low_url) else (5 if ".mp3" in low_url else 2))
    seed_bonus = 6 if track.from_seed else 0
    final_rel = min(100, relevance)
    final_reli = max(0, min(100, reliability))
    return ScoreResult(accepted, final_rel, final_reli, final_rel * 12 + final_reli * 2 + fmt_bonus + seed_bonus, reasons)


def rank_and_deduplicate_tracks(
    tracks: Iterable[Track],
    query: str,
    *,
    limit: int = 15,
    intent: str = "song",
    detected_artist: str = "",
    artist_split_ambiguous: bool | None = None,
    collab_artists: Iterable[str] = (),
    detected_title: str = "",
    detected_album: str = "",
    aliases: Iterable[str] = (),
    title_aliases: Iterable[str] = (),
    expanded_track_titles: Iterable[str] = (),
    require_relevance: bool = True,
    allow_previews: bool = False,
    allow_covers: bool = False,
) -> list[Track]:
    by_url: dict[str, Track] = {}
    for raw in tracks:
        t = normalize_uploader_track(raw, user_query=query)
        key = canonical_audio_url(t.audio_url)
        if key and key not in by_url:
            by_url[key] = t

    eff_intent = "song" if intent == "auto" else intent
    entities = parse_query_entities(query, eff_intent)
    eff_artist = detected_artist or entities.detected_artist
    eff_ambig = entities.artist_split_ambiguous if artist_split_ambiguous is None else artist_split_ambiguous
    eff_collab = list(collab_artists) or entities.collab_artists
    eff_title = detected_title or entities.detected_title
    eff_album = detected_album or entities.detected_album
    eff_aliases = list(dict.fromkeys([*aliases, *entities.artist_aliases]))
    eff_title_aliases = list(dict.fromkeys([*title_aliases, *entities.title_aliases]))

    scored: list[tuple[int, Track]] = []
    for t in by_url.values():
        res = score_track_for_intent(
            t,
            query=query,
            intent="radio" if (not require_relevance and t.is_radio) else eff_intent,
            detected_artist=eff_artist,
            artist_split_ambiguous=eff_ambig,
            collab_artists=eff_collab,
            detected_title=eff_title,
            detected_album=eff_album,
            aliases=eff_aliases,
            title_aliases=eff_title_aliases,
            expanded_track_titles=expanded_track_titles,
            allow_previews=allow_previews,
            allow_covers=allow_covers,
        )
        if require_relevance:
            if not res.accepted:
                continue
            scored.append((res.score, t))
        else:
            if not t.is_radio and not allow_covers and is_cover_or_derivative_track(t, user_query=query):
                continue
            if not t.is_radio and not allow_previews:
                if t.duration_ms and 0 < t.duration_ms < 60_000:
                    continue
                if t.file_size_bytes and 0 < t.file_size_bytes < 650_000:
                    continue
            scored.append((res.score if res.accepted else res.relevance * 4 + 50, t))

    scored.sort(key=lambda x: x[0], reverse=True)
    seen_songs: set[str] = set()
    primary: list[Track] = []
    dupes: list[Track] = []
    for _, t in scored:
        song_key = f"{to_simplified_cjk(clean_track_title(t.title)).lower()}|{to_simplified_cjk(t.artist).lower()}"
        if song_key in seen_songs:
            dupes.append(t)
        else:
            seen_songs.add(song_key)
            primary.append(t)
    return (primary + dupes)[:limit]
