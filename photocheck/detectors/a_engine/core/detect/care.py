"""Labelled medical and insurance fields, without interpreting clinical text."""

from __future__ import annotations

import re

from ..contract import CARE_NAMES

_NUMBER = r"\s*(?:编号|号码|号)"
_EN = r"(?<![A-Z0-9])"
_EN_NUMBER = r"\s*(?:NUMBER|NO\.?|ID|#)(?![A-Z])"
LABELS = (
    rf"(?P<patient_name>(?:患者|病人|就诊人|体检人|受检者)(?:\s*姓名)?|{_EN}PATIENT\s+NAME\b)"
    rf"|(?P<policyholder_name>投保人(?:\s*姓名)?|{_EN}POLICY\s*HOLDER\s+NAME\b)"
    rf"|(?P<insured_name>被保(?:险)?人(?:\s*姓名)?|{_EN}INSURED(?:\s+PERSON)?\s+NAME\b)"
    rf"|(?P<medical_record>(?:病历本?|病案){_NUMBER}|{_EN}(?:MRN\b|MEDICAL\s+RECORD{_EN_NUMBER}))"
    rf"|(?P<visit_number>(?:就诊卡?|门诊卡?|住院|挂号|体检|诊疗卡|诊察卡){_NUMBER}|"
    rf"{_EN}(?:VISIT|PATIENT){_EN_NUMBER})"
    rf"|(?P<social_security>(?:社会保障|社保)(?:卡卡?|个人)?{_NUMBER}|{_EN}SOCIAL\s+SECURITY{_EN_NUMBER})"
    rf"|(?P<health_insurance>(?:医疗保险|医保)(?:卡卡?|个人|参保)?{_NUMBER}|{_EN}HEALTH\s+INSURANCE{_EN_NUMBER})"
    rf"|(?P<policy_number>(?:保险单|保单|保险合同){_NUMBER}|{_EN}POLICY{_EN_NUMBER})"
    r"|(?P<care_stop>科室|年龄|出生日期|就诊日期|就诊时间|住院日期|体检日期|检查日期|报告日期|"
    r"床号|病区|诊断|医师|医生|药品|规格|检验项目|检查项目|参考值|费用|保费|保额|保险期间|"
    r"生效日|签名|签字|盖章|(?<![A-Z0-9])(?:AGE|SEX|DOB|GENDER|DEPT|PREMIUM)(?![A-Z]))"
)

# Reject incomplete cells, units and prompts. A bare role without a separator can
# introduce prose (e.g. 患者须知) rather than a name.
_NAME = re.compile(
    r"(?:[\u3400-\u9fff](?: *[\u3400-\u9fff]){1,4}|"
    r"[A-Za-z][A-Za-z'-]{0,23}(?:[ /]+[A-Za-z][A-Za-z'-]{0,23}){1,3})"
)
_NOT_NAME = re.compile(
    r"本人|同上|未知|不详|请|填写|未填|不适用|公司|保险|医院|信息|须知|姓名|签署|"
    r"内科|外科|儿科|门诊|住院|单人|个人|团体|匿名|保密|待定|"
    r"\b(?:NAME|UNKNOWN|NOT|PLEASE|SAME|NONE)\b", re.I
)
_ID = re.compile(r"[A-Za-z0-9]+(?:[ -][A-Za-z0-9]+)*")
_DATE = re.compile(r"(?:19|20)\d{2}-?(?:0?[1-9]|1[0-2])-?(?:0?[1-9]|[12]\d|3[01])")


def value_end(kind: str, value: str) -> int:
    """Accept a whole labelled cell, never the digit prefix of a test result."""
    cell = re.split(r"[,，、。；;|【】\n]", value, maxsplit=1)[0].rstrip()
    if kind in CARE_NAMES:
        name = cell if cell.isascii() else cell.replace(" ", "")
        return len(cell) if _NAME.fullmatch(cell) and not _NOT_NAME.search(name) else 0
    # Do not turn a delimited amount or number into a shorter valid ID.
    if re.match(r"[,，、]\s*[0-9]", value[len(cell):].lstrip()):
        return 0
    if not 4 <= len(cell) <= 40 or not _ID.fullmatch(cell):
        return 0
    compact = cell.replace(" ", "")
    if not 4 <= len(compact) <= 32 or sum(c.isdigit() for c in compact) < 4:
        return 0
    if re.search(r"\d(?:MG|ML|MCG|MMOL|IU|KG|MM|G|UG|CM)$", compact, re.I):
        return 0
    if _DATE.fullmatch(compact) or any(not part.isdigit() for part in cell.split()[1:]):
        return 0
    return len(cell)
