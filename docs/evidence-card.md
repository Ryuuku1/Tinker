# Evidence Card

Use this optional summary to see what changed, what was checked and what still
needs a decision. It does not replace the [check receipts](../policies/evidence.md#check-receipts-and-final-handoff)
in the full handoff or add a new gate.

## Copy this template

```markdown
**Change:** <user-visible result>
**Source checked:** <product revision; add diff/file fingerprints if dirty>
**Result:** <overall status and what it applies to>
**Checked:** <check, observed outcome and scope; point to its receipt>
**Open:** <failure, skipped or unrun check, or unknown result; explain why>
**Next:** <one or two concrete checks or decisions>
```

Name failures and skips even if other checks passed. A check that did not run
has no observed exit status; an unknown outcome is not a pass. Keep the actual
command, working directory, pre-check source identity, exit status and result
in the receipt. Do not put credentials in the card. In a shareable copy, omit
private paths, raw logs, personal data and private links; omit or redact any
screenshots that show them too. Say what was withheld rather than implying it
was reviewed or attached. Nothing is collected or shared automatically.

## When the change is visual

Name the approved reference and revision, the part of it that matters (layout,
type, color or component state), and the targets it covers. For an actual
comparison, identify the checked source or build, target (browser or native
app), viewport or device, theme and state. Use [the existing running-application
guidance](../policies/app-verification.md) for running checks and keeping evidence.

Compare what was rendered against the named reference. Separate a build or
static review from a rendered comparison; neither replaces an interaction
check. A fixture screenshot only supports claims about that fixture and
target, not another platform or the deployed app. If a render or human review
is missing, name it as open rather than calling the design approved.

### Example: Parcel Desk (fictional)

- **Change:** Keep queue filters together above the shipment list.
- **Source checked:** Candidate B (fictional identifier).
- **Reference:** Approved Queue v2: keep the heading above the filters and
  the count readable. Light theme, populated on phone and empty on desktop.

| Check | Example outcome | What it shows |
| --- | --- | --- |
| Static checks | Passed | No type errors; not proof of layout or interaction. |
| Browser render, 320 CSS px, populated | Passed | Controls wrap below the heading without hiding the count. |
| Browser render, 1440 CSS px, empty | Failed | The empty-state heading overlaps the count. |
| Keyboard navigation | Not run | No keyboard pass was performed. |

- **Result:** Partial. No design approval or deployment claimed.
- **Next:** Fix the desktop overlap, then recheck both widths and verify keyboard
  operation before asking for visual sign-off.
