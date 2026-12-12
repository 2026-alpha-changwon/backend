"""현재 개발 대상 지역의 공식 행정동과 법정동 대응입니다."""

from datetime import date


SOURCE_URL = "https://www.mois.go.kr/frt/bbs/type001/commonSelectBoardArticle.do?bbsId=BBSMSTR_000000000052&nttId=130674"
REFERENCE_DATE = date(2026, 10, 30)

# 행정안전부 KIKmix.20261026에서 현재 개발 DB 법정동 코드와 대응하는 모든 행을 추렸습니다.
LEGAL_DONGS = {
    "4812710400": (("4812751000", "회원1동"), ("4812754500", "석전동")),
    "4812710700": (("4812755000", "회성동"),),
}
