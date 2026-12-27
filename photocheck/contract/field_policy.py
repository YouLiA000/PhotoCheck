"""Shared display and redaction policy for extended OCR fields."""

FIELD_NAMES = {
    "contact_name": "姓名", "postal_address": "地址或门牌", "email": "邮箱",
    "wechat": "微信号", "qq": "QQ 号", "bank_card": "银行卡号", "otp": "验证码",
    "password": "密码或口令", "tracking": "快递单号", "barcode_text": "条码下方号码",
    "passenger_name": "乘客姓名", "ticket_number": "票号", "travel_order": "出行订单号",
    "booking_ref": "订座编号", "passport": "护照号", "driver_license": "驾驶证号",
    "student_id": "学号", "license_plate": "车牌号", "room_number": "房间号",
    "patient_name": "患者姓名", "policyholder_name": "投保人姓名", "insured_name": "被保险人姓名",
    "medical_record": "病历号", "visit_number": "就诊号", "social_security": "社保号",
    "health_insurance": "医保号", "policy_number": "保单号",
}

SOLID_FIELDS = frozenset({
    "bank_card", "otp", "password", "passport", "driver_license", "student_id",
    "ticket_number", "travel_order", "booking_ref",
    "medical_record", "visit_number", "social_security", "health_insurance", "policy_number",
})
