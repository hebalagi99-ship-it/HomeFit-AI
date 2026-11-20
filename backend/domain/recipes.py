from dataclasses import dataclass


@dataclass(frozen=True)
class Food:
    name: str
    lookup_name: str
    food_code: str
    aliases: tuple[str, ...]


@dataclass(frozen=True)
class Recipe:
    key: str
    title: str
    primary_key: str
    primary_name: str
    parts: tuple[tuple[Food, int], ...]
    steps: tuple[str, ...]


PORK = ("돼지", "돼지고기", "돈육", "육류", "고기")
CHICKEN = ("닭", "닭고기", "닭가슴살", "가금류", "육류", "고기")
BEEF = ("소고기", "쇠고기", "소불고기", "우육", "육류", "고기")
FISH = ("생선", "어류", "해산물")
COD = ("대구", *FISH)
MACKEREL = ("고등어", *FISH)
SHRIMP = ("새우", "꽃새우", "갑각류", "해산물")
SQUID = ("오징어", "연체류", "해산물")
EGG = ("달걀", "계란", "난류", "알")
SOY = ("두부", "순두부", "대두", "콩", "콩류")
SAUCE = ("간장", "대두", "콩", "밀", "참기름", "참깨", "마늘")
SPICY_SAUCE = (*SAUCE, "고추", "고추장", "고춧가루", "마늘", "양파")
KIMCHI = ("김치", "배추", "고추", "고춧가루", "마늘", "젓갈", "새우", "생선", "해산물")
RICE = Food("쌀밥", "쌀밥", "D301-022000000-0001", ("쌀", "밥", "백미", "곡류"))
BROWN_RICE = Food("현미밥", "현미밥", "D101-050000000-0001", ("쌀", "밥", "현미", "곡류"))
BROCCOLI = Food("데친 브로콜리", "브로콜리, 데친것", "R106-092000047-0000", ("브로콜리", "채소"))
TOFU = Food("두부조림", "두부조림", "D111-517000000-0001", (*SOY, *SPICY_SAUCE))
BOILED_EGG = Food("삶은 달걀", "달걀, 삶은것", "R110-003000046-0000", EGG)
STEAMED_SHRIMP = Food("찐 새우", "새우, 꽃새우, 찐것", "R211-717073949-0000", SHRIMP)
CHICKEN_SOUP = Food("닭곰탕", "닭곰탕", "D105-213000000-0001", (*CHICKEN, "대파", "마늘"))
COD_SOUP = Food("맑은 대구탕", "해담은 맑은 대구탕", "P120-600060000-1131", (*COD, *SOY, "무", "대파", "마늘", "채소"))
STEAMED_EGG = Food("계란찜", "계란찜", "P123-210020300-0295", (*EGG, "대파"))
BEEF_SOUP = Food("소고기무국", "소고기무국", "P123-207020300-0514", (*BEEF, *SAUCE, "무", "대파"))
BEEF_JANGJORIM = Food("소고기 장조림", "소고기 장조림", "P123-210020300-0187", (*BEEF, *SAUCE))
SOUP_CODES = {CHICKEN_SOUP.food_code, COD_SOUP.food_code, BEEF_SOUP.food_code,
              "P123-208020300-0091", "D106-291030000-0001", "D111-514000000-0001"}

SIDE_OPTIONS = {
    "pork-stir-fry-plate": (((BROCCOLI, 80),), ((TOFU, 75),), ((BOILED_EGG, 50), (BROCCOLI, 65)),
                           ((CHICKEN_SOUP, 150), (BROCCOLI, 60))),
    "chicken-dakgalbi-rice": (((BROCCOLI, 80),), ((TOFU, 70),), ((BOILED_EGG, 50),), ((CHICKEN_SOUP, 140),)),
    "spicy-squid-rice": (((BROCCOLI, 90),), (), ((TOFU, 75),), ((COD_SOUP, 160),)),
    "chicken-curry-rice": (((BROCCOLI, 80),), (), ((BOILED_EGG, 50),), ((TOFU, 70), (BROCCOLI, 60))),
    "chicken-dakgalbi-fried-rice": (((BROCCOLI, 80),), (), ((TOFU, 75),), ((CHICKEN_SOUP, 150),)),
}


RECIPES = (
    Recipe(
        "pork-stir-fry-plate", "양파 제육볶음 한상", "pork", "돼지고기",
        ((Food("양파 제육볶음", "돼지고기볶음(제육볶음)", "D110-465000000-0001", (*PORK, *SPICY_SAUCE)), 150),
         (RICE, 200), (BROCCOLI, 80)),
        ("고추장, 간장, 다진 마늘을 섞어 얇게 썬 돼지고기에 버무려요.",
         "달군 팬에 돼지고기와 양파를 넣어 고기가 완전히 익을 때까지 볶아 밥과 함께 담아요."),
    ),
    Recipe(
        "chicken-dakgalbi-rice", "피망 닭갈비 덮밥", "chicken", "닭고기",
        ((Food("피망 닭갈비", "닭볶음(닭갈비)_닭가슴살_피망", "D110-462155200-0001",
               (*CHICKEN, *SPICY_SAUCE, "피망", "채소")), 180), (RICE, 200), (BROCCOLI, 80)),
        ("닭가슴살과 피망, 양파를 먹기 좋게 썰어요.",
         "닭고기를 고추장 양념에 볶아 완전히 익힌 뒤 밥 위에 올려요."),
    ),
    Recipe(
        "beef-bulgogi-bowl", "채소 소불고기 덮밥과 달걀", "beef", "소고기",
        ((Food("채소 소불고기 덮밥", "소불고기덮밥", "P123-201020300-1823",
               (*BEEF, *SAUCE, "양파", "당근", "채소", "밥", "쌀")), 460), (BOILED_EGG, 100)),
        ("얇게 썬 소고기에 간장과 다진 마늘을 넣고 양파, 당근과 함께 볶아요.",
         "익힌 불고기를 밥 위에 올리고 삶은 달걀을 곁들여요."),
    ),
    Recipe(
        "braised-tofu-brown-rice", "매콤 두부조림과 현미밥", "tofu", "두부",
        ((TOFU, 170), (BROWN_RICE, 205), (BROCCOLI, 80)),
        ("물기를 닦은 두부를 도톰하게 썰어 팬에서 노릇하게 익혀요.",
         "간장, 고춧가루, 마늘을 푼 양념을 부어 졸이고 현미밥과 브로콜리를 곁들여요."),
    ),
    Recipe(
        "shrimp-fried-rice", "새우채소볶음밥", "shrimp", "새우",
        ((Food("새우채소볶음밥", "새우볶음밥", "P123-201020200-1026",
               (*SHRIMP, *EGG, *SAUCE, "쌀", "밥", "양파", "당근", "채소")), 300), (STEAMED_SHRIMP, 80)),
        ("잘게 썬 양파와 당근을 볶고 새우와 달걀을 넣어 익혀요.",
         "밥과 간장을 넣어 볶고, 찐 새우를 더 얹어요."),
    ),
    Recipe(
        "spicy-squid-rice", "매콤 오징어 덮밥", "squid", "오징어",
        ((Food("매콤 오징어 덮밥", "오징어덮밥", "P123-201020300-2197",
               (*SQUID, *SPICY_SAUCE, "쌀", "밥", "채소")), 410), (BROCCOLI, 90)),
        ("오징어와 양파를 썰어 고추장과 마늘을 넣고 센 불에 볶아요.",
         "완전히 익힌 오징어를 밥 위에 얹어요."),
    ),
    Recipe(
        "pork-kimchi-stew-plate", "돼지고기 김치찌개 한상", "pork", "돼지고기",
        ((Food("돼지고기 김치찌개", "돼지고기김치찌개", "P123-208020300-0091",
               (*PORK, *KIMCHI, *SOY, *SAUCE, "양파")), 300), (RICE, 200), (TOFU, 95)),
        ("돼지고기와 잘 익은 김치를 냄비에서 볶다가 물을 부어 끓여요.",
         "고기가 완전히 익으면 밥과 양념에 졸인 두부를 차려요."),
    ),
    Recipe(
        "chicken-dakgalbi-fried-rice", "닭갈비 김치볶음밥", "chicken", "닭고기",
        ((Food("닭갈비 김치볶음밥", "볶음밥_닭갈비 볶음밥", "D201-017000000-0003",
               (*CHICKEN, *KIMCHI, *SPICY_SAUCE, "쌀", "밥", "채소")), 330), (BROCCOLI, 80)),
        ("잘게 썬 닭갈비와 김치를 볶아 닭고기를 완전히 익혀요.",
         "밥을 넣어 양념이 고루 묻도록 볶아요."),
    ),
    Recipe(
        "chicken-curry-rice", "감자 닭고기 카레라이스", "chicken", "닭고기",
        ((Food("감자 닭고기 카레", "닭고기카레볶음", "P123-212020300-2365",
               (*CHICKEN, "카레", "밀", "우유", "양파", "감자", "당근", "채소")), 250),
         (RICE, 200), (BROCCOLI, 80)),
        ("감자, 양파, 당근과 닭고기를 큼직하게 썰어 볶아요.",
         "물과 카레 양념을 넣고 재료가 푹 익으면 밥 위에 올려요."),
    ),
    Recipe(
        "beef-vegetable-bibimbap", "소고기 나물비빔밥", "beef", "소고기",
        ((Food("소고기 나물비빔밥", "비빔밥", "D101-018000000-0001",
               (*BEEF, *EGG, *SPICY_SAUCE, "쌀", "밥", "시금치", "콩나물", "당근", "채소")), 430),),
        ("콩나물과 시금치는 데치고 당근과 다진 소고기는 각각 볶아요.",
         "밥에 나물, 소고기, 익힌 달걀을 올리고 고추장과 참기름을 넣어 비벼요."),
    ),
    Recipe(
        "grilled-cod-rice", "대구구이와 두부조림 한상", "cod", "대구",
        ((Food("대구구이", "대구, 구운것", "R211-065033950-0000", COD), 160), (RICE, 200), (TOFU, 95)),
        ("물기를 닦은 대구 살을 팬에서 앞뒤로 구워 속까지 익혀요.",
         "대구구이에 따뜻한 밥과 간장 양념에 졸인 두부를 곁들여요."),
    ),
    Recipe(
        "cod-soup-plate", "맑은 대구탕과 현미밥", "cod", "대구",
        ((COD_SOUP, 350), (BROWN_RICE, 200), (TOFU, 95)),
        ("무를 썰어 물에 먼저 끓이고 대구와 다진 마늘을 넣어요.",
         "대구가 속까지 익으면 대파를 넣고, 현미밥과 두부조림을 곁들여요."),
    ),
    Recipe(
        "soy-egg-rice", "간장 달걀비빔밥과 두부조림", "egg", "달걀",
        ((Food("간장 달걀비빔밥", "간장계란밥", "P123-201020200-0999",
               (*EGG, *SAUCE, "쌀", "밥")), 300), (TOFU, 90)),
        ("달걀을 팬에서 익혀 따뜻한 밥에 올려요.",
         "간장과 참기름을 조금 넣어 비비고 두부조림을 곁들여요."),
    ),
    Recipe(
        "soft-tofu-stew-plate", "순두부 김치찌개와 달걀 한상", "tofu", "두부",
        ((Food("순두부 김치찌개", "순두부찌개_김치", "D106-291030000-0001",
               (*SOY, *KIMCHI, *EGG, *SPICY_SAUCE, *PORK)), 320), (RICE, 200), (BOILED_EGG, 100)),
        ("김치를 볶고 물을 부어 끓인 뒤 순두부를 넣어 한소끔 더 끓여요.",
         "따뜻한 밥과 삶은 달걀을 곁들여 한 상으로 차려요."),
    ),
    Recipe(
        "chicken-soup-plate", "닭곰탕과 밥", "chicken", "닭고기",
        ((CHICKEN_SOUP, 350),
         (RICE, 200), (TOFU, 100)),
        ("닭고기를 대파와 마늘을 넣은 물에 속까지 익도록 끓여요.",
         "익은 닭고기를 찢어 국물에 넣고 밥과 두부조림을 곁들여요."),
    ),
    Recipe(
        "beef-rice-balls", "소고기 채소 주먹밥과 달걀", "beef", "소고기",
        ((Food("소고기 채소 주먹밥", "소고기주먹밥", "P123-203020200-2044",
               (*BEEF, *SAUCE, "양파", "당근", "채소", "쌀", "밥")), 195), (BOILED_EGG, 50), (BROCCOLI, 80)),
        ("다진 소고기와 잘게 썬 채소를 팬에서 간장과 함께 볶아요.",
         "익힌 소고기와 채소를 밥에 섞어 주먹밥을 만들고 달걀과 데친 브로콜리를 곁들여요."),
    ),
    Recipe(
        "egg-broccoli-brown-rice-bowl", "브로콜리 달걀 현미덮밥", "egg", "달걀",
        ((BOILED_EGG, 100), (BROWN_RICE, 190), (BROCCOLI, 90), (TOFU, 80)),
        ("삶은 달걀을 굵게 으깨고 데친 브로콜리를 한입 크기로 썰어요.",
         "따뜻한 현미밥에 달걀과 브로콜리를 올리고 두부조림과 조림 양념을 조금 더해요."),
    ),
    Recipe(
        "shrimp-broccoli-brown-rice-bowl", "새우 브로콜리 현미볼", "shrimp", "새우",
        ((STEAMED_SHRIMP, 155), (BROWN_RICE, 205), (BROCCOLI, 100), (TOFU, 65)),
        ("찐 새우는 껍질을 벗기고 데친 브로콜리는 한입 크기로 잘라요.",
         "현미밥에 따뜻한 새우와 브로콜리를 담고 두부조림을 곁들여요."),
    ),
    Recipe(
        "chicken-brown-rice-porridge", "닭곰탕 현미죽과 달걀", "chicken", "닭고기",
        ((CHICKEN_SOUP, 300), (BROWN_RICE, 190), (BOILED_EGG, 85), (BROCCOLI, 70)),
        ("닭곰탕의 닭고기를 잘게 찢고 국물에 현미밥을 넣어 저어 가며 끓여요.",
         "밥알이 부드러워지면 닭고기를 넣고 한소끔 더 끓인 뒤 삶은 달걀과 데친 브로콜리를 곁들여요."),
    ),
    Recipe(
        "grilled-mackerel-brown-rice", "고등어구이와 브로콜리 현미 한상", "mackerel", "고등어",
        ((Food("고등어구이", "고등어구이", "P120-001010000-F001-000", MACKEREL), 140),
         (BROWN_RICE, 180), (BROCCOLI, 90)),
        ("고등어의 물기를 닦고 팬에 껍질 쪽부터 올려 앞뒤로 익혀요.",
         "가시를 살펴 제거하고 현미밥과 데친 브로콜리를 곁들여요."),
    ),
    Recipe(
        "braised-mackerel-egg-plate", "무 넣은 고등어조림과 계란찜", "mackerel", "고등어",
        ((Food("고등어조림", "고등어조림", "D111-509000000-0001", (*MACKEREL, *SPICY_SAUCE, "무")), 185),
         (RICE, 180), (STEAMED_EGG, 95)),
        ("무를 냄비 바닥에 깔고 고등어와 간장 양념을 넣어 익을 때까지 조려요.",
         "달걀을 풀어 대파와 함께 찌고 고등어조림과 밥을 차려요."),
    ),
    Recipe(
        "salmon-broccoli-rice", "연어구이와 브로콜리 덮밥", "salmon", "연어",
        ((Food("연어구이", "연어구이", "D308-388000000-0001", ("연어", *FISH)), 145),
         (BROWN_RICE, 180), (BROCCOLI, 100)),
        ("연어를 팬에 껍질 쪽부터 올리고 뒤집어 속까지 익혀요.",
         "구운 연어를 한입 크기로 나누고 데친 브로콜리와 함께 현미밥 위에 올려요."),
    ),
    Recipe(
        "spanish-mackerel-tofu-rice", "삼치구이와 두부조림 한상", "spanish_mackerel", "삼치",
        ((Food("삼치구이", "삼치구이", "D108-383000000-0001", ("삼치", *FISH)), 155),
         (RICE, 180), (TOFU, 85)),
        ("삼치의 물기를 닦고 팬에 넣어 앞뒤로 속까지 익혀요.",
         "따뜻한 밥에 구운 삼치와 두부조림을 곁들여요."),
    ),
    Recipe(
        "hairtail-egg-rice", "갈치구이와 계란찜 현미 한상", "hairtail", "갈치",
        ((Food("갈치구이", "갈치구이", "P120-600060000-3573", ("갈치", *FISH)), 145),
         (BROWN_RICE, 185), (STEAMED_EGG, 100)),
        ("손질한 갈치를 팬에 올려 앞뒤로 익히고 먹기 전에 가시를 제거해요.",
         "달걀을 풀어 대파를 넣어 찌고 현미밥과 같이 담아요."),
    ),
    Recipe(
        "pork-jangjorim-egg-rice", "돼지고기 장조림 달걀 덮밥", "pork", "돼지고기",
        ((Food("돼지고기 장조림", "돼지고기 장조림", "P114-300030000-0388", (*PORK, *SAUCE)), 145),
         (RICE, 200), (BOILED_EGG, 70), (BROCCOLI, 75)),
        ("돼지고기를 삶아 결대로 찢고 간장과 마늘을 넣어 조려요.",
         "밥 위에 장조림을 올리고 삶은 달걀과 데친 브로콜리를 더해요."),
    ),
    Recipe(
        "beef-radish-soup-plate", "소고기무국과 장조림 한상", "beef", "소고기",
        ((BEEF_SOUP, 340), (RICE, 215), (BEEF_JANGJORIM, 120)),
        ("소고기와 채 썬 무를 볶은 뒤 물과 대파를 넣어 푹 끓여요.",
         "소고기무국에 따뜻한 밥과 간장에 졸인 소고기 장조림을 곁들여요."),
    ),
    Recipe(
        "chicken-potato-stew-rice", "감자 닭볶음탕 현미 한상", "chicken", "닭고기",
        ((Food("닭볶음탕", "닭볶음탕", "D111-514000000-0001", (*CHICKEN, *SPICY_SAUCE, "감자", "당근")), 270),
         (BROWN_RICE, 185), (BROCCOLI, 80)),
        ("닭과 감자, 당근에 고추장 양념과 물을 넣어 끓여요.",
         "닭고기와 감자가 속까지 익으면 현미밥과 브로콜리를 곁들여요."),
    ),
    Recipe(
        "steamed-egg-tofu-rice", "파 계란찜과 두부조림 한상", "egg", "달걀",
        ((STEAMED_EGG, 210), (RICE, 200), (TOFU, 95)),
        ("달걀물에 잘게 썬 대파를 넣고 중탕으로 부드럽게 익혀요.",
         "밥 위에 계란찜을 얹고 두부조림을 곁들여요."),
    ),
    Recipe(
        "stir-fried-squid-brown-rice", "오징어 채소볶음과 현미밥", "squid", "오징어",
        ((Food("오징어볶음", "오징어볶음", "D110-488000000-0001", (*SQUID, *SPICY_SAUCE, "양파", "당근")), 220),
         (BROWN_RICE, 185), (STEAMED_EGG, 100)),
        ("오징어와 양파, 당근을 먹기 좋게 썰어 고추장 양념과 함께 볶아요.",
         "오징어를 속까지 익혀 현미밥과 계란찜을 곁들여요."),
    ),
    Recipe(
        "beef-jangjorim-broccoli-rice", "소고기 장조림과 브로콜리 현미밥", "beef", "소고기",
        ((BEEF_JANGJORIM, 165), (BROWN_RICE, 205), (STEAMED_EGG, 150), (BROCCOLI, 75)),
        ("삶은 소고기를 결대로 찢고 간장과 마늘을 넣어 조려요.",
         "현미밥에 장조림을 얹고 계란찜과 데친 브로콜리를 곁들여요."),
    ),
    Recipe(
        "grilled-tofu-egg-brown-rice", "노릇한 두부구이와 계란찜 현미 한상", "tofu", "두부",
        ((Food("두부구이", "두부구이", "P123-212020300-0682", (*SOY, *SAUCE)), 210),
         (BROWN_RICE, 200), (STEAMED_EGG, 130), (BROCCOLI, 75)),
        ("두부를 도톰하게 썰어 물기를 제거한 뒤 팬에서 양면을 노릇하게 익혀요.",
         "두부에 간장 양념을 가볍게 얹고 현미밥, 계란찜, 데친 브로콜리를 담아요."),
    ),
)
