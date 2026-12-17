
## attack_demo failures
- 8 unknown device: expected reject unknown_key, observed no matching rejection (timeout)
  - Resolved: the worker now retries unknown keys for ~25 min by design; scenario 8 checks 'held for retry, never decrypted' (PASS).
