
## attack_demo failures
- 8 unknown device: expected reject unknown_key, observed no matching rejection (timeout)
  - Resolved: the worker now retries unknown keys for ~25 min by design; scenario 8 checks 'held for retry, never decrypted' (PASS).

## attack_demo failures
- 9 out-of-range readings: expected accepted, no 400 on live channel, QuestDB count(value > 220) == 0, observed live=received, live_has_400=False, questdb_count=210

## attack_demo failures
- 9 out-of-range readings: expected accepted, no 400 on live channel, QuestDB count(value > 220) == 0, observed live=received, live_has_400=False, questdb_count=210
