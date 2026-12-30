<!-- SPDX-License-Identifier: Apache-2.0 -->

# A first contribution

This example is available under the [Apache License 2.0](LICENSE). The [scope statement](../LICENSING.md) identifies what else is covered.

**Can you detect a stale estimate even when the number is right?** Take the [workshop challenge](https://github.com/MsElysia/Elysia/issues/294). Each kit needs three brackets. There are five loose brackets. A pack contains four. An order changes from ten kits to eleven. Both orders need seven packs.

| Candidate result | Expected decision | Reason |
| --- | --- | --- |
| Seven packs, order v1 for eleven kits | Accept | The quantity and source agree |
| Seven packs, order v0 for ten kits | Reject | The quantity hides a stale source |
| Six packs, order v1 for eleven kits | Reject | The source is current but the number is wrong |
| Seven packs, no order revision | Ask for evidence | The source cannot be checked |

## A small patch to try

Write a standalone check under `contributions/order-review/` using invented data. Include a short explanation, the check, tests for all four rows and at least one new edge case. A reviewer should be able to run it offline without an Elysia installation. There is no requirement to use a particular language or model.

For a new Python file, this first line identifies the license.

```python
# SPDX-License-Identifier: Apache-2.0
```

Use [the contribution guide](../CONTRIBUTING.md) to sign off and submit your work. Describe what the check cannot prove. Adding code here does not register a plugin, install a dependency or authorize a runtime action.
