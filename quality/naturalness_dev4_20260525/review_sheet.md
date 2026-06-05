# Dev4 Naturalness Review

## Scope
- Voice owner: `delivery`, `upsell`, `closing`
- Goal: reduce `scripted wording` and make stage delivery more human without raising TTS latency
- Tested on the current default ElevenLabs voice: `yMBZR4SLoc24wOJLWAB2` (`Solomiya Vitlitska - Podcast Pro`)

## Profiles Tested
- `delivery-clear` vs `natural`
- `sales-soft` (retuned) vs `natural`
- `closing-warm` vs `natural`

## Delivery Prompt
- Before audio: [delivery_prompt_before.mp3](file:///root/handoff_audit_20260524/ai_sales_call_full_handoff_20260524/project/quality/naturalness_dev4_20260525/before/delivery_prompt_before.mp3)
- After audio: [delivery_prompt_after.mp3](file:///root/handoff_audit_20260524/ai_sales_call_full_handoff_20260524/project/quality/naturalness_dev4_20260525/after/delivery_prompt_after.mp3)
- Candidate compare: [delivery_prompt_natural.mp3](file:///root/handoff_audit_20260524/ai_sales_call_full_handoff_20260524/project/quality/naturalness_dev4_20260525/candidates/delivery_prompt_natural.mp3), [delivery_prompt_delivery_clear.mp3](file:///root/handoff_audit_20260524/ai_sales_call_full_handoff_20260524/project/quality/naturalness_dev4_20260525/candidates/delivery_prompt_delivery_clear.mp3)
- Text change:
  - before: `Добре, тоді давайте коротко по доставці: Нова пошта чи Укрпошта?`
  - after: `Добре. Куди вам зручніше відправити: Новою поштою чи Укрпоштою?`
- Measured:
  - latency: `2556.3 ms -> 1293.6 ms`
  - duration: `4.78 s -> 4.60 s`
- Verdict: `delivery-clear` goes to prod for `delivery`

## Upsell Prompt
- Before audio: [upsell_prompt_before.mp3](file:///root/handoff_audit_20260524/ai_sales_call_full_handoff_20260524/project/quality/naturalness_dev4_20260525/before/upsell_prompt_before.mp3)
- After audio: [upsell_prompt_after.mp3](file:///root/handoff_audit_20260524/ai_sales_call_full_handoff_20260524/project/quality/naturalness_dev4_20260525/after/upsell_prompt_after.mp3)
- Candidate compare: [upsell_prompt_natural.mp3](file:///root/handoff_audit_20260524/ai_sales_call_full_handoff_20260524/project/quality/naturalness_dev4_20260525/candidates/upsell_prompt_natural.mp3), [upsell_prompt_sales_soft.mp3](file:///root/handoff_audit_20260524/ai_sales_call_full_handoff_20260524/project/quality/naturalness_dev4_20260525/candidates/upsell_prompt_sales_soft.mp3)
- Text change:
  - before: `Чудово, доставку вже зафіксувала Новою поштою до Львова, поштомат 245. Ще є покращена версія AirStyle Pro: вона має потужніший мотор і краще тримає укладку, а доплата лише 500 гривень. Хочете, додам?`
  - after: `Все, по доставці записала Новою поштою до Львова, поштомат 245. Є ще AirStyle Pro: має потужніший мотор і краще тримає укладку, доплата лише 500 гривень. Цікаво коротко?`
- Measured:
  - latency: `2176.0 ms -> 2220.4 ms`
  - duration: `14.89 s -> 14.39 s`
  - candidate compare: `natural 15.60 s`, `sales-soft 15.36 s`
- Verdict: retuned `sales-soft` stays in prod for `upsell`

## Closing
- Before audio: [closing_before.mp3](file:///root/handoff_audit_20260524/ai_sales_call_full_handoff_20260524/project/quality/naturalness_dev4_20260525/before/closing_before.mp3)
- After audio: [closing_after.mp3](file:///root/handoff_audit_20260524/ai_sales_call_full_handoff_20260524/project/quality/naturalness_dev4_20260525/after/closing_after.mp3)
- Candidate compare: [closing_prompt_natural.mp3](file:///root/handoff_audit_20260524/ai_sales_call_full_handoff_20260524/project/quality/naturalness_dev4_20260525/candidates/closing_prompt_natural.mp3), [closing_prompt_closing_warm.mp3](file:///root/handoff_audit_20260524/ai_sales_call_full_handoff_20260524/project/quality/naturalness_dev4_20260525/candidates/closing_prompt_closing_warm.mp3)
- Text change:
  - before: `Добре, тоді залишаємо ваш варіант без змін. Завтра передамо на відправку, очікуйте повідомлення. Гарного дня.`
  - after: `Добре, тоді залишаємо ваш варіант. Завтра передамо на відправку. Гарного дня.`
- Measured:
  - latency: `1611.0 ms -> 1392.8 ms`
  - duration: `7.60 s -> 6.27 s`
- Verdict: `closing-warm` goes to prod for `closing`

## Prod Choice
- Voice stays: `yMBZR4SLoc24wOJLWAB2`
- Stage profile mapping:
  - `delivery -> delivery-clear`
  - `upsell -> sales-soft`
  - `closing -> closing-warm`
- Acceptance summary:
  - `scripted wording`: reduced by shorter delivery/upsell/closing copy
  - `naturalness`: improved through stage-specific profile mapping instead of one shared `natural`
  - `latency`: no material regression; `upsell` stays within `+44.4 ms`, while `delivery` and `closing` are faster

## Notes
- Full synthesis metadata: [before/metadata.json](file:///root/handoff_audit_20260524/ai_sales_call_full_handoff_20260524/project/quality/naturalness_dev4_20260525/before/metadata.json), [after/metadata.json](file:///root/handoff_audit_20260524/ai_sales_call_full_handoff_20260524/project/quality/naturalness_dev4_20260525/after/metadata.json), [candidates/metadata.json](file:///root/handoff_audit_20260524/ai_sales_call_full_handoff_20260524/project/quality/naturalness_dev4_20260525/candidates/metadata.json)
- Broad `tests.test_binotel_sip_bridge_service` still has unrelated red cases in downstream delivery logic; naturalness validation used focused voice/profile tests only.
