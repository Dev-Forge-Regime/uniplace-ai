# app/services/tools/db_schema.py
"""
LLM에게 전달할 DB 스키마 정의.

Text-to-SQL에서 LLM이 올바른 SQL을 생성하려면
정확한 테이블명, 컬럼명, 관계, enum 값을 알아야 합니다.

어떤 테이블의 어떤 행·컬럼을 실제로 읽을 수 있는지는 백엔드의 AiDataContract가 정한다
(uni-place-backend .../domain/ai/application/tool/AiDataContract.java). 이 문서는 LLM 안내용이며,
여기 없는 컬럼(비밀번호 해시, 주민등록번호, 예약자 이름·전화번호 등)은 백엔드가 쿼리에서 빼고 실행한다.
"""

DB_SCHEMA = """
[UNI PLACE DB 스키마]
⚠️ 테이블명 정확히 사용. building(단수)·rooms(복수) 혼용 주의.

== 회원 테이블 (관리자 전체 조회, 로그인 사용자는 query_my_data로 본인 행만) ==
▶ users: user_id(PK) user_nm user_email user_birth user_tel user_nickname user_role(user/admin) last_login_at user_st delete_yn
  (회원수 조회: SELECT COUNT(*) FROM users WHERE delete_yn='N'  /  역할별: GROUP BY user_role)

== 시스템 관리 테이블 ==
▶ banner: ban_id(PK) ban_title ban_url ban_order ban_st(active/inactive) start_at end_at created_at updated_at
  (활성 배너: WHERE ban_st='active')
▶ affiliate: affiliate_id(PK) building_id(FK) affiliate_nm affiliate_ceo affiliate_tel business_no affiliate_fax
  (제휴업체 조회: SELECT affiliate_id, affiliate_nm, building_id FROM affiliate)
▶ company_info: company_id(PK) company_nm company_ceo business_no company_tel company_email company_addr created_at updated_at

== 공개 테이블 ==
▶ building: building_id(PK) building_nm building_addr build_size exist_elv(Y/N) parking_capacity delete_yn
▶ rooms: room_id(PK) room_no building_id(FK) floor room_size room_type(one_room/two_room/three_room/loft/share) pet_allowed_yn(Y/N) deposit rent_price manage_fee rent_type(monthly_rent/stay) room_st(available/reserved/contracted/repair/cleaning) room_capacity room_options delete_yn
  room_options: 영문 저장(aircon,desk,refrigerator,washer,bed,wardrobe,microwave,TV)
  ⚠️ LIKE 검색: (r.room_options LIKE '%에어컨%' OR r.room_options LIKE '%aircon%') 형태
▶ reviews: review_id(PK) user_id room_id(FK) rating(1~5) review_title review_ctnt read_count like_count created_at
▶ common_space: space_id(PK) space_nm building_id(FK) space_capacity space_floor space_options space_desc
▶ room_reservation: tour_id(PK) building_id(FK) room_id(FK) tour_start_at tour_end_at tour_st(requested/confirmed/ended/cancelled) created_at
  ⚠️ user_id 컬럼 없음 → query_my_data 사용 불가. 예약자 이름·전화번호는 조회할 수 없음
▶ board: board_id(PK) board_title user_id board_ctnt read_count code created_at anonymity(Y/N)
  (anonymity='Y' 글은 user_id가 NULL로 나온다)
▶ notice: notice_id(PK) notice_title notice_ctnt notice_st(active/inactive) read_count created_at
▶ faq: faq_id(PK) faq_title faq_ctnt is_active(1/0) created_at
▶ company_info: company_info_id(PK) company_nm company_ceo company_tel company_email company_addr
▶ product_building_stock: stock_id(PK) prod_id(FK→product) building_id(FK→building) stock updated_at
  (prod_nm은 product 테이블 JOIN 필요: JOIN product p ON pbs.prod_id=p.prod_id)
  (건물별 판매 가능 여부는 stock > 0, product.prod_st='on_sale'과 상품 가격으로 확인)

== 로그인 필요 테이블 (query_my_data + WHERE user_id=\'{{user_id}}\' 필수) ==
▶ contract: contract_id(PK) user_id room_id(FK) contract_start contract_end deposit rent_price manage_fee payment_day contract_st(requested/approved/active/ended/cancelled)
▶ space_reservations: reservation_id(PK) user_id building_id(FK) space_id(FK) sr_start_at sr_end_at sr_no_people sr_st(requested/confirmed/cancelled)
▶ complain: comp_id(PK) user_id comp_title comp_ctnt comp_st(pending/received/in_progress/resolved/closed) importance(high/medium/low) ai_reason reply_ck created_at
▶ payment: payment_id(PK) user_id service_goods_id(FK) total_price captured_price payment_st(ready/paid/cancelled/pending/disputed) provider paid_at
  ⚠️ created_at 컬럼 없음. 정렬은 paid_at 사용. query_my_data 필수.
  상품명 조회 시 JOIN service_goods sg ON p.service_goods_id=sg.service_goods_id
▶ service_goods: service_goods_id(PK) service_goods_cd service_goods_nm is_active display_order
▶ qna: qna_id(PK) user_id qna_title qna_ctnt qna_st created_at (1:1 문의, 로그인 필요)
▶ orders: order_id(PK) user_id order_st total_price payment_id order_created_at (본인 주문만 조회 가능)
▶ order_items: order_item_id(PK) order_id(FK) prod_id building_id order_quantity order_price (본인 주문 상품만 조회 가능. orders와 order_id로 연결)
▶ monthly_charge: charge_id(PK) contract_id(FK) charge_type billing_dt price charge_st (로그인 필요, 본인 계약분만)

[빌딩명] 한글→영문 변환 필수 (DB는 영문 저장)
  유니플레이스/유니플A → Uniplace A | 유니플B → Uniplace B | 유니플C → Uniplace C
  검색: WHERE b.building_nm LIKE '%Uniplace A%'

[핵심 규칙]
- building/rooms: WHERE delete_yn=\'N\' 필수
- 방 조회: SELECT r.room_id, r.room_no, r.floor, r.deposit, r.rent_price, r.manage_fee, r.room_options, b.building_nm FROM rooms r JOIN building b ON r.building_id=b.building_id WHERE r.delete_yn=\'N\' AND b.delete_yn=\'N\'
- 로그인 테이블: WHERE user_id=\'{user_id}\' 필수
- SELECT만 허용, LIMIT 50
"""
