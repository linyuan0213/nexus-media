import regex as re


class ReleaseGroupsMatcher:
    """
    识别制作组、字幕组
    """

    RELEASE_GROUPS = {
        "0ff": ["FF(?:(?:A|WE)B|CD|E(?:DU|B)|TV)"],
        "1pt": [],
        "52pt": [],
        "audiences": ["Audies", "AD(?:Audio|E(?:|book)|Music|Web)"],
        "azusa": [],
        "beitai": ["BeiTai"],
        "btschool": ["Bts(?:CHOOL|HD|PAD|TV)", "Zone"],
        "carpt": ["CarPT"],
        "chdbits": ["CHD(?:|Bits|PAD|(?:|HK)TV|WEB)", "StBOX", "OneHD", "Lee", "xiaopie"],
        "discfan": [],
        "dragonhd": [],
        "eastgame": ["(?:(?:iNT|(?:HALFC|Mini(?:S|H|FH)D))-|)TLF"],
        "filelist": [],
        "gainbound": ["(?:DG|GBWE)B"],
        "hares": ["Hares(?:|(?:M|T)V|Web)"],
        "hd4fans": [],
        "hdarea": ["HDA(?:pad|rea|TV)", "EPiC"],
        "hdatmos": [],
        "hdbd": [],
        "hdchina": ["HDC(?:|hina|TV)", "k9611", "tudou", "iHD"],
        "hddolby": ["D(?:ream|BTV)", "(?:HD|QHstudI)o"],
        "hdfans": ["beAst(?:|TV)"],
        "hdhome": ["HDH(?:|ome|Pad|TV|WEB)"],
        "hdpt": ["HDPT(?:|Web)"],
        "hdsky": ["HDS(?:|ky|TV|Pad|WEB)", "AQLJ"],
        "hdtime": [],
        "HDU": [],
        "hdvideo": [],
        "hdzone": ["HDZ(?:|one)"],
        "hhanclub": ["HHWEB"],
        "hitpt": [],
        "htpt": ["HTPT"],
        "iptorrents": [],
        "joyhd": [],
        "keepfrds": ["FRDS", "Yumi", "cXcY"],
        "lemonhd": ["L(?:eague(?:(?:C|H)D|(?:M|T)V|NF|WEB)|HD)", "i18n", "CiNT"],
        "mteam": ["MTeam(?:|TV)", "MPAD"],
        "nanyangpt": [],
        "nicept": [],
        "oshen": [],
        "ourbits": ["Our(?:Bits|TV)", "FLTTH", "Ao", "PbK", "MGs", "iLove(?:HD|TV)"],
        "piggo": ["PiGo(?:NF|(?:H|WE)B)"],
        "ptchina": [],
        "pterclub": ["PTer(?:|DIY|Game|(?:M|T)V|WEB)"],
        "pthome": ["PTH(?:|Audio|eBook|music|ome|tv|WEB)"],
        "ptmsg": [],
        "ptsbao": ["PTsbao", "OPS", "F(?:Fans(?:AIeNcE|BD|D(?:VD|IY)|TV|WEB)|HDMv)", "SGXT"],
        "pttime": [],
        "putao": ["PuTao"],
        "soulvoice": [],
        "springsunday": ["CMCT(?:|V)"],
        "sharkpt": ["Shark(?:|WEB|DIY|TV|MV)"],
        "tccf": [],
        "tjupt": ["TJUPT"],
        "totheglory": ["TTG", "WiKi", "NGB", "DoA", "(?:ARi|ExRE)N"],
        "U2": [],
        "ultrahd": [],
        "others": [
            "B(?:MDru|eyondHD|TN)",
            "C(?:fandora|trlhd|MRG)",
            "DON",
            "EVO",
            "FLUX",
            "HONE(?:|yG)",
            "N(?:oGroup|T(?:b|G))",
            "PandaMoon",
            "SMURF",
            "T(?:EPES|aengoo|rollHD )",
            "NTb",
            "QxR",
            "Tigole",
            "YIFI",
            "RARBG",
            "FGT",
            "PSA",
            "ION10",
            "WELP",
            "SiGMA",
            "Vyndros",
            "DRACULA",
            "PLAYREADY",
            "BLUTONiUM",
            "MZABI",
            "BHDStudio",
            "FraMeSToR",
            "EPSiLON",
            "iFT",
            "ZQ",
            "LEGi0N",
            "KiNGS",
            "ABSOLUT",
            "MAJESTiC",
            "NOSiViD",
            "HQM",
            "Geek",
            "Cinefeel",
            "iROBOT",
        ],
        "anime": [
            "ANi",
            "HYSUB",
            "KTXP",
            "LoliHouse",
            "MCE",
            "Nekomoe kissaten",
            "Nekomoe",
            "(?:Lilith|NC)-Raws",
            "织梦字幕组",
            "喵萌奶茶屋",
            "喵萌Production",
            "Sakurato",
            "SweetSub",
            "CASO",
            "DMG",
            "Airota",
            "千夏字幕组",
            "极影字幕社",
            "漫猫字幕社",
            "UHA-WING",
            "UHAWING",
            "幻之字幕组",
            "幻之",
            "星空字幕组",
            "ZMX字幕组",
            "霜庭云花",
            "酷漫404",
            "百冬练习组",
            "波洛咖啡厅",
            "豌豆字幕组",
            "风之圣殿",
            "桜都字幕组",
            "冷番补完",
            "轻之国度",
            "DHR動研",
            "悠哈璃羽",
            "悠哈璃羽字幕社",
            "雪飘工作室",
            "MIR",
            "银色夜叉",
            "VCB-Studio",
            "VCB-S",
            "AI-Raws",
            "Snow-Raws",
            r"[A-Za-z0-9]+(?:[-.][A-Za-z0-9]+)*-Raws",
            r"[A-Za-z0-9\u4e00-\u9fff]{2,}(?:Sub|Fansub)",
            r"[A-Za-z0-9]+(?:[-.][A-Za-z0-9]+)*-Studio",
            r"[\u4e00-\u9fff]{2,}(?:字幕组|字幕社|发布组|压制组|工作室|字幕|合成|动漫)",
            "Skymoon-Raws",
            "NC-Raws",
            "Lilith-Raws",
            "ANK-Raws",
            "DBD-Raws",
            "SAIO-Raws",
            "RUELL-Next",
            "RUELL-Next",
            "orion origin发布组",
            "jibaketa合成",
            "c.c动漫",
            "GJ.Y",
            "ReinForce",
            "Moozzi2",
            "Beatrice-Raws",
            "LittleBakas!",
            "DragsterPS",
            "Kamigami",
            "Ohys-Raws",
            "LowPower-Raws",
            "UCCUSS",
            "SEED",
            "NCNR",
            "七秒王国",
            "千夏",
            "北宇治字幕组",
            "离谱Sub",
            "离谱",
        ],
    }

    def __init__(self):
        self.custom_release_groups = None
        self.custom_separator = None
        release_groups = []
        for site_groups in self.RELEASE_GROUPS.values():
            for release_group in site_groups:
                release_groups.append(release_group)
        self._release_groups = "|".join(release_groups)

    def match(self, title=None, groups=None):
        """
        :param title: 资源标题或文件名
        :param groups: 制作组/字幕组
        :return: 匹配结果
        """
        if not title:
            return ""
        if not groups:
            if self.custom_release_groups:
                groups = f"{self._release_groups}|{self.custom_release_groups}"
            else:
                groups = self._release_groups
        title = f"{title} "
        groups_re = re.compile(rf"(?<=[-@\[￡【&\s])(?:{groups})(?=[@.\s\]】])", re.I)
        # 处理一个制作组识别多次的情况，保留顺序
        unique_groups = []
        for item in re.findall(groups_re, title):
            if item not in unique_groups:
                unique_groups.append(item)
        separator = self.custom_separator or "@"
        return separator.join(unique_groups)

    def update_custom(self, release_groups=None, separator=None):
        """
        更新自定义制作组/字幕组，自定义分隔符
        """
        self.custom_release_groups = release_groups
        self.custom_separator = separator
