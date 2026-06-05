# Postomat City Before/After

- Scope: `delivery / postomat` under `elevenlabs_realtime` STT path.
- Target: `Київ, поштомат 1010` should reach `review_delivery_details` without false `confirm_delivery`.

## Before

- Source trace: `data/conversation_logs/order-ab-elevenlabs-001.jsonl`
- Step 1: `А-а-а, Київ, пошта МАТ 1010.` kept only `delivery_city=Київ`; bot replied that branch number was not captured.
- Step 2: `Три тисячі десять — це поштомат.` set `delivery_point_type=pickup_machine`, but still did not recover `delivery_branch`.
- Step 3: flow stayed in repair loop and continued asking for the postomat number again.

## After

- Source report: `postomat_city_mini_set_report.json`
- Result: `3/3` passed, `accepted=3`, `review_delivery_details=3`.
- Covered cases:
- `Нова пошта, Київ, поштомат 1010`
- `А-а-а, Київ, пошта МАТ 1010.`
- `Київ, три тисячі десять - це поштомат.`
- All three now resolve to `delivery_method=nova_poshta`, `delivery_city=Київ`, `delivery_branch=1010`, `delivery_point_type=pickup_machine`.
- Review reply now stays on the correct summary: `Нова пошта (Київ, поштомат 1010)`.

## Safety

- Invalid pickup-machine numeric tails are not promoted to review when Nova Poshta lookup has no match.
- Delivery still requires review confirmation before `confirm_delivery`, so the change does not introduce auto-confirm.
