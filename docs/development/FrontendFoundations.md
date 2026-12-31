# Frontend foundations

> Use [Workspace architecture](../workspace/architecture/Architecture.md) for current service ownership.
> References to retired terminal clients and the former runtime describe
> [the earlier implementation](https://github.com/EchoTrigger/centaeris/blob/c306564ab97a3f02417230ab156855dc10220f73/docs/development/FrontendFoundations.md).

Desktop and Web should use upstream implementations for common frontend
capabilities so product work can concentrate on agent execution, useful views
and delivery. Desktop established the accepted foundation. Web now shares its
underlying primitives without adopting Desktop page or chat interaction policies.
The accepted compact light visualization reference remains the Desktop visual baseline.

## Shared package and host policy

`packages/ui` owns the upstream-derived Nova components,
headless Base UI entry points, Motion and panel-library entry points, theme
declarations, the document-scoped theme store and platform-preference provider.
Consumers import explicit package subpaths. React remains a peer dependency;
host controllers own their business state and asynchronous request lifetimes.

Desktop's existing component modules forward to the shared Nova components.
Web composes the headless primitives with its existing CSS, labels and layout;
it does not import Desktop's Tailwind reset or palette overrides. Shared theme
declarations retain their existing values. Icon defaults remain 1.5 in Desktop
and 2 in Web. The provider respects the platform's reduced-motion preference.

Web retains its independent model and effort controls, confirmation flow,
centered/new-conversation input behavior, navigation, attachment flow and draft
ownership. Its transcript still folds process details on the first final answer
and respects manual reopening and closing. The disclosure component retains
Web's lazy mounting, reading-anchor behavior and animation timing while using
Motion mini underneath. Sharing components does not change Web's stream,
authority reconciliation, virtual-list controller or execution environment.

Real DOM tests protect menu selection, dismissal, focus, disabled states,
confirmation and drafts. Browser disclosure tests protect visible reading
position, close/reopen continuity and reduced motion. Both product gates check
the shared package; the Web image and standalone build install its workspace
dependency closure.

Web navigation preferences are owned by `workspaceNavigationState.ts`, scoped by
authenticated user and Workspace. The shared `@centaeris/ui/state` entry exposes
upstream Zustand; it owns no navigation policy. Native `details` retain their
keyboard behavior. Group/project folding and desktop sidebar visibility use a
versioned localStorage record. Scroll offsets use a separate sessionStorage
record for the conversation directory, settings categories and developer docs.
Only opaque identities, flags and offsets are stored; selected Sessions and
categories continue to follow the authorized URL.

Scroll tracking stays outside reactive state and flushes on page hide, document
hide or reader unmount. Restoring waits for navigation rows and visible geometry;
a hidden/collapsed sidebar must not overwrite its last readable offset. Desktop
visibility survives reloads. Compact chat drawers remain transient, start closed
and close on navigation; they share folding and scroll without changing the
desktop preference. Account settings without a Workspace have their own user
scope. Storage restrictions retain usable state in the current document.

## Interface copy

In Web and Desktop, show each fact once. Use spacing and alignment to group
related controls. Add a heading only when it helps users find or distinguish
content. Skip instructions that repeat a control's label or explain a routine
action.

Put essential guidance beside the action. Keep scope, permissions, credential
rules, and destructive consequences explicit. Explain how to recover from errors.
Preserve heading structure and accessible names when removing visible text.

## Web interface roles

Home owns the removable getting-started guide. Its steps link to real features,
use server-reported completion and reflect the current member's role. Each step
has a separate checkbox; manual checked and unchecked values persist and take
precedence over automatic completion. Dismissal
is stored per user and Workspace, changes only after server acknowledgement, and
is restored explicitly through Home's Help menu. Navigation, refresh and releases
do not reset it. Empty business lists keep their existing controls without empty
state copy; active searches report a compact result count beside the query.
Loading, errors and actionable configuration or authorization blockers remain
separate feedback. Guide actions do not generate sample business records.

Selecting a group under **Groups** opens **Members**. The **Chat** tab lets
administrators choose a model, thinking effort, switching policy and shared
libraries. **All members** supplies the workspace defaults. Custom groups can
inherit them or choose their own. Selecting a library never grants read access.

Preview resolves the unsaved settings for the group or one of its members.
It does not publish settings. Conflicts identify the affected groups. Edits
remain local to the selected group when switching tabs or groups. Reloading
after a revision conflict discards that draft.

The **Title generation** selector in **Models** is optional. Clearing
it disables asynchronous session titles; selecting it uses low reasoning when
supported, independently of conversation model preferences.
Generated titles preserve the first prompt's language, never
replace manual names, and do not change navigation order. Archive titles stay on
one line and fade at the end while their action buttons remain visible.

Saved template connections offer a single action to fetch models from the
provider. Place it at the right edge of the toolbar, opposite the model count.
Custom connections also support manual model entry.

In model discovery, each row shows the model name, context window and maximum
output. Show known limits as read-only token counts. Use a dash for each missing
limit until the user selects the model. Then show an input for that limit only.
Keep labels visible on narrow screens and keep selections across searches.

Use neutral text for errors, failure states and failed tool output in both themes.
Explain the failure in words and keep recovery actions and screen reader alerts
available. Reserve red action text and icons for permanent deletion of saved
content, including archived conversations and items purged from Recently Deleted.
Confirmation dialogs use neutral buttons by default. The caller explicitly marks
permanent deletion. Keep moves to Recently Deleted and all management actions
neutral. Explain consequences in the confirmation even when a configuration
change cannot be undone.

This document defines the intended roles and host boundaries. Shared color defaults
come from `packages/ui/src/theme.css`. Web overrides surface roles in its own
`styles/theme.css`: rail, reading canvas, static cards, and raised/input surfaces
form distinct luminance layers. Cards use fill and spacing without perimeter
outlines; keyboard controls retain a thin neutral focus outline, while text entry
uses its caret without an additional focus frame. Catalog and Home entries
use full-width single-column cards, including on wide screens. Selected and hovered
navigation retains text/icon emphasis without a background fill. Web control geometry comes from
`packages/workspace/web/src/styles/theme.css`; conversation type values come from
`styles/chat-typography.css` and map to elements in `styles/transcript-theme.css`.
`docs/workspace/reference/WebChatPresentation.md` describes those reading roles
and motion rules. Update a changed role's implementation, documentation and
existing acceptance fixture together.

Web's settings and member-administration surfaces use these control roles:

| Role | Geometry or treatment | Uses |
| --- | --- | --- |
| Compact control | 32px minimum height | Row actions, page entry actions, dialog footer buttons |
| Form control | 36px height | Text fields and selects in Workspace dialogs |
| Coarse-pointer control | 44px minimum target; 16px editable text | The same controls on touch devices |
| Entry action | Outline | Invite and edit entry points |
| Commit action | Neutral solid surface | Save, create and copy |
| Secondary action | Ghost | Cancel, close and return |
| Management action | Neutral controls and explicit consequences | Member removal, ownership transfer, invitation replacement and revocation |
| Permanent deletion | Danger color on the action and its confirmation | Delete archived conversations or permanently delete items from Recently Deleted |

The page heading stays left aligned and entry actions share its header. Personal
settings forms use a 720px maximum content column; member lists retain the wider
Web content column. Narrow layouts reflow the existing content and actions.
Workspace navigation, settings and the user group list use a neutral row
fill on hover and a stronger fill for the current entry. Keep the label
weight steady. Other Web controls use text weight, a check or the existing
icon state to distinguish the current entry.
Keyboard focus uses a thin neutral outline in both themes, without an accent
glow. Catalogs in Plugins and Home use permanently visible bordered cards with
gaps; Inbox uses the same treatment in a single column. Card collections do not
also draw separators between adjacent entries. Existing
dialog focus containment, opener restoration and busy dismissal rules remain
owned by their current components.

Feedback stays with the action that needs a response. Field validation stays in
the form. Member invitation, copy, transfer, removal, reissue and revoke failures
stay in the active dialog with its input and target retained. Editing the input,
retrying, or opening a new dialog clears the previous dialog error. Role-change
failures remain on the member page. Only successful member-operation notices
auto-dismiss. Submission keeps controls busy until its request settles; it never
silently closes the dialog or discards a rejected draft.

In **Security**, **Signed-in devices** shows each browser login, its sign-in
method and its expiry. A row action ends that login. **Sign out of all devices**
requires confirmation and includes the current browser. The sidebar signs out
only the current browser. **Single sign-out** appears on the current row when
the provider supports it. Centaeris ends the local login before opening the
provider's sign-out page.

When an external login reaches its seven-day limit, the server can direct
the browser back to the original provider. A valid provider login returns
the user to the requested page. The app keeps chat drafts in tab storage
and does not replay failed requests. Other unsaved edits can be lost.
Revocation and logout never start provider sign-in. If the provider is
unavailable, the user can sign in manually. Password users can sign in
again in the existing dialog without leaving the page.

The first examples are account security, member administration and chat/tool
reading. Desktop retains its existing host-specific layout and interactions;
Web uses the same body, metadata and code type values without importing Desktop
page CSS.

## Capability ownership

| Capability | Implementation | Product-owned boundary |
| --- | --- | --- |
| Components and visual language | shadcn/ui Base UI + Nova | Theme tokens, business composition and platform chrome |
| Icons | One exact Lucide version; Desktop uses LucideProvider with a 1.5 stroke width | Brand marks and domain-specific illustrations |
| Complex animation and frame scheduling | Motion | Reader lifecycle, scroll anchoring and output completeness |
| Resizable workspace | react-resizable-panels | Default layout, visibility, constraints and remembered user sizes |
| In-app sorting | dnd-kit React | Authoritative session order and asynchronous persistence |
| Shared reactive view state | Zustand vanilla stores and selectors | Scoped ownership, host adapters and domain projections |
| Inline visual content | json-render React | Core catalog, strict validation and portable text semantics |
| Large lists | Existing TanStack Virtual | Follow mode and transcript presentation |
| Editors and terminals | Existing CodeMirror and xterm | Host file and terminal adapters |
| Routing, localization and browser storage | Existing React Router, i18next and idb where used | Product routes, copy and persistent data contracts |

Exact dependency versions live in package manifests and the workspace lockfile.
Desktop uses the Base UI Nova registry (`base-nova`), rather than reusing the
former `new-york` setup. The CLI configuration identifies the selected registry;
changing this setting alone does not migrate existing components.

## Desktop integration

`packages/ui/src/components` exposes the shared upstream-derived Nova primitives.
Business components compose these primitives. Focus trapping, keyboard selection,
outside dismissal and floating positioning belong to Base UI. The shadcn MIT
notice is preserved in `THIRD_PARTY_NOTICES.md`. Element resets stay in the CSS
base layer so they cannot override the generated component utilities. Simple
hover transitions and upstream popup CSS remain appropriate; Motion owns the
custom animated interactions and frame scheduling. Native View Transition owns
browser snapshots; Motion mini executes their clip animation. The pinned Motion
runtime supports `pseudoElement` but its option type omits it, so a narrow typed
options extension is protected by a real Motion-to-WAAPI integration test.

Workspace panels use library constraints and separators. Product code retains
symmetric size limits, a useful minimum width, equal-split reset, remembered
user resizing, and a compact single-view arrangement. Resizing across embedded
previews temporarily prevents iframes from consuming the pointer.

Pinned sessions use the library's pointer and keyboard sorting. Keyboard users
pick up with Space, move with arrow keys, save with Space and cancel with Escape.
A save includes the complete authoritative list, is not reentrant, and cannot
overwrite a catalog changed during a drag. Failed writes return to the
controller's reconciled order. Native file upload uses browser file interfaces.

## Desktop pages and interactions

Preserve familiar layouts and icon meanings when adopting new components.
Keep existing entry points.

Settings categories occupy the existing application sidebar slot. The toolbar
Back and Forward controls own return navigation; settings has no separate Back
button. Hiding the sidebar preserves the active category and retained chat view.
Settings, model services and extensions share a centered 720px content column,
with responsive insets and left-aligned headings. Plugins and Skills retain their
upper-left selector in list and detail views. Skills starts at All sources and
groups Personal and System entries; plugin-owned skills remain under their plugin.
Management entry actions use Nova outline buttons; saving and confirmation use
the shared neutral solid-surface role. Cancel, refresh and return actions use
ghost buttons. Focus, links and explicit warning/error meanings keep their
existing semantic colors.

Theme selection lives in Settings → Appearance. The application bar keeps
navigation and application menus without a theme shortcut. Workspace headings expand and collapse the whole group; the separate menu owns rename and
removal. The selected state uses text emphasis rather than an additional check.
New chat uses a short local-time greeting and the same two-row ChatComposer as
an existing conversation. Startup restores the last workspace and loads the
session catalog without selecting a conversation. Workspace identity and input
position are independent:

| Trigger | Composer state | Position |
| --- | --- | --- |
| Startup or New chat | Welcome, with the remembered workspace | Center |
| Select or open a workspace | Preserve the current draft state | Unchanged |
| Type, edit, clear or submit a draft | Welcome, awaiting the first response | Center |
| First assistant text, reasoning, tool content or error | Conversation | Bottom |
| Edit or clear input after response begins | Conversation | Bottom |
| Explicitly select a conversation | Conversation | Bottom |

Draft submission and automatic session adoption keep the composer centered until
actual assistant content arrives. Motion supplies the non-bouncing spring
transition with a 0.6-second visual duration only for the first response; reduced
motion moves immediately. Explicit conversation selection places its composer at
the bottom directly and stops any previous response-docking animation.
New chat returns directly to the centered welcome position, including after a
management-page detour or while response docking is still in progress.

The workspace chooser sits outside the input's upper left and opens upward
throughout a new draft. It shows Choose workspace until selected, then the folder
name and the same menu for switching. The trigger sizes to its content, up to
320px including icons and padding, constrained by the composer on narrow windows.
Only names beyond that available width use ellipsis. The greeting contains no
workspace label.
Selection retains the draft and input node. Sending stays
unavailable until a workspace is selected; browsing or cancelling never creates
a session. The bottom toolbar places Add context on the left. The right side places
the context ring before the model menu and Send/Stop. The context popover opens
above its trigger with end alignment and automatic collision avoidance.
The model menu separates
model choices from an Effort submenu using an inset rule. Base UI reserves room
for that submenu to open to the right. Usage numbers appear only in context
details; the resting context control is an icon.

The transcript scroll viewport spans the main pane; horizontal padding keeps its
text column aligned with the composer. Its visible bottom stops above the
measured composer dock, so following and the return-to-latest button cannot
settle beneath input controls. Live row resize consumes ResizeObserver box data
and reports changed heights once instead of forcing layout for every notification.

Conversation entry and sent-turn anchoring keep following through deferred row
measurements. Scroll notifications from initial positioning, virtual-row
compensation or composer viewport resizing cannot change reading intent. Reserved
reply space is retained until the response consumes it or the reader takes control. Wheel, navigation keys, touch movement
and scrollbar interaction pause following before the viewport moves. A downward
gesture already at the real end leaves following enabled. Detail expansion also
pauses immediately.

The Web transcript view separates input intent from actual movement. Inert wheel,
touch or navigation-key input does not detach following. Actual upward movement
or a requested older-history page pauses it. Chromium can apply scrolling before
a passive wheel listener runs, so input timestamps do not overwrite the last
observed position; native scroll and programmatic positioning maintain that
baseline. Latest-answer visibility and read acknowledgements remain independent
of automatic following.

TanStack owns virtual measurements, ranges and stable row keys. One content-anchor
controller preserves reading position while older pages are inserted, including
insertion within an existing answer. It captures the visible content before the
DOM commit, rather than a scroll offset at request start. Native scrolling updates
the target position and moves it to currently visible content when the old point
leaves the viewport. Opening a disclosure selects its title as the reading point;
returning to latest releases history anchoring.

The controller owns size corrections until committed measurements and pending
content or visual renderers have settled. Deferred renderers expose their pending
layout through aria-busy. Initial row refs retain their estimated or cached size
until ResizeObserver reports the committed layout. TanStack's direct DOM updates
publish measured row positions and spacer height together before paint, preventing
new history or deferred visuals from overlapping the following turn. The same
geometry notification restores the reading anchor and schedules the latest
follower even when the visible range is unchanged. Ordinary virtual-row resize
corrections are applied after the new spacer height commits; outside an active
content anchor, only rows entirely above the viewport receive those corrections.
Retained referenced text is rendered synchronously from the bounded content
cache, so returning to a virtual row does not commit a loading placeholder.

Transcript overscan keeps a six-row minimum and expands by measured distance to
cover two viewports before and after the visible range, capped at sixty extra
rows on each side. This handles mixed short/long turns without mounting the
whole history. Referenced content readers share in-flight reads for the same
content range. Clearing the view invalidates those reads; a late completion
cannot erase the replacement request or repopulate the cache.

Initial route and conversation reads keep their layout without loading copy.
Pending titles and conversation content stay blank while data is loading;
an empty-conversation message requires an authoritative snapshot. Errors and
paused reads retain their existing feedback and recovery actions. Internal
projection, replay and materialization stages are not UI copy. A selected view
stays internally loading until its snapshot resolves, including the first render.

The first snapshot waits for the bounded transcript, active runs and pending
questions. Runtime configuration and context usage refresh independently after
that snapshot is applied; neither optional read can hide or clear the body.
Their results use the existing session-request ownership plus a per-view refresh
identity, so switching away and back cannot accept an older visit's response.
Metadata updates preserve newer canonical values and use the existing view-cache
persistence. Cached content remains visible during bounded incremental checks.

Live assistant text uses the existing Motion presentation queue as it arrives;
runtime confirmation never gates its visibility. Completion drains the same
mounted reader under the live per-frame budget; its 200ms catch-up target never
forces a large backlog to appear at once. Historical messages remain static. Event reduction keeps its
existing 128-payload and 4ms frame budgets, with no additional transport buffer.

Each live model text block retains one renderer identity and keyed section while
it becomes a process record or final answer. Archiving preserves its exact source
prefix and lets the existing Motion queue drain; it creates a separate identity
for the next reply, including equal wording. Process summaries are bounded
previews of the same reply and do not duplicate an available streamed source.
Tools and authoritative run status update immediately while pending text catches
up. Static history, corrections, errors and reduced-motion behavior retain their
existing immediate presentation. Reader state remains owned by the mounted turn,
without a global presentation cache or additional frame scheduler.

Chat rows reserve their right-hand status for a Lucide LoaderCircle during work,
or an attention dot for unread completion and questions requiring a reply.
Opening a chat acknowledges unread completion; answering clears question attention.
The existing foreground catalog discovery also reads Runtime activity, with at
most two background question lookups in flight. It has no separate timer,
transcript hydration, or retry loop; stale discovery cannot overwrite newer
foreground events or selection. Runtime facts remain authoritative.

Sidebar row menus use explicit rename/save/cancel and confirmed deletion. Preview
panes use keyboard-operated tabs, adjacent-tab focus after closing, an overflow
list, retained view state, and retry for failed reads. Resources remain available
from both the welcome surface and an existing conversation. Slash commands expose configuration in the current chat: model and reasoning
choices remain inline, while model services, Skills and Plugins reuse their
existing managers in a dialog. These commands do not navigate to Settings.
Questions and MCP configuration retain labelled controls and owned async receipts.

Settings provides Appearance and Model services. Connection editing, model tests,
custom model parameters and removals retain explicit saving, cancellation and
failure recovery. Plugins and Skills share list/detail navigation, source and
scope information, search, enablement and installation flows. Scheduled tasks
exposes the Host list and occurrence history; creating or changing schedules
continues through the agent. A page cannot imply a backend capability that the
Host does not provide.

The toolbar and navigation share one background without top or left dividers.
The main surface rounds only its left corners. Closing navigation removes its
entire width and focusable controls while retaining disclosure state; the window
toolbar stays fixed. Icon controls use accessible names without hover labels.
Application menus open below their trigger in window-content coordinates, use
explicit English labels and native editing roles, and contain no separators.
Workspace selection uses File → Open Folder (Ctrl+O) or the welcome input’s
Choose workspace menu. Both reuse the existing Host actions. With no workspace
selected, New chat does not create a directory or start a conversation.

The shared welcome and conversation composer reserves two text lines above its
existing toolbar, with a 112px minimum frame and unchanged automatic growth.
Short user bubbles fit their text and padding instead of forcing a minimum width.

## Color roles

Desktop maps shared theme roles through its foundation layer; Nova utilities,
transcript components and portable visuals consume those roles. Color indicates
purpose rather than the amount of nested content:

| Surface or meaning | Role |
| --- | --- |
| Main reading canvas | Surface color |
| Sidebar and actual containment | Surface variant |
| Selection and stronger interaction emphasis | Surface container and hover |
| Fenced code and expanded tool output | Transparent code surface |
| Inline code within prose | Subtle inline-code surface |
| Primary and supporting text | On-surface and process text |
| Diff, failures, warnings and keyboard focus | Existing semantic colors |

Code reading areas retain spacing, scrolling and copy controls without a separate
large filled panel. Chat and workspace Markdown previews use the same code role
in light and dark themes. CodeMirror retains its main-canvas background and
purposeful active-line/diff highlighting.

## State boundaries

Session catalogs, workspace catalogs and preview tabs use one Zustand store per
mounted controller. Saved preview scopes remain inside that owner. Theme stores
are scoped to a document; platform listeners connect for the first consumer and
disconnect after the last. The content-range cache uses Zustand for reactive
capacity snapshots while retaining its existing bounded reads and identity
rules. Existing chat selectors continue to use Zustand.

React component-local state and DOM references remain local. Request ownership,
abort handles and stale-response checks remain in host-facing controllers.
CodeMirror and xterm retain their internal state. Server authority, execution
cancellation and persistence contracts remain in Core and the existing hosts.
Migrating a subscription mechanism does not redefine those contracts.

Web's shared presentation subscription also carries scoped revision invalidation.
Context usage, Agent history and visible work lists use the owned
`useRevisionRefresh` lifecycle instead of periodic component timers. Shared
primitives do not change Web's terminal folding, reader position, drafts or
transcript ownership. See [Web presentation delivery](../workspace/architecture/WebPresentation.md)
for retry budgets, database observation costs and deployment requirements.

## Inline visualizations

The built-in `inline-visualizations` System Skill teaches when and how to emit
portable relationships. Its reference is generated from Core with the browser
contracts; the ordinary root prompt keeps general policy. The System Skill bundle
is packaged with Desktop and discovered through the existing Runtime mechanism.

The shared adapter validates content before delegating presentation to a host.
Desktop and Web lazily load the same Nova mapping and accepted compact visual
language from `frontend-foundations`. Transport, message ownership and host
interaction stay outside that adapter.
Ordered explanations use a thin left guide and neutral circular nodes without progress
states or number circles. The centered reference resource chain keeps its arrows;
actual containment uses nested surfaces. Both clients inherit their application
surface, text, boundary and semantic status colors in both themes. Labels can
wrap in narrow panels. Icons use the same Lucide dependency
as other application components. The preview uses the production Markdown and
renderer path, rather than example-specific presentation overrides.

Web rendering consumes the portable answer content independently of skill
installation. Hosted deployments discover `inline-visualizations` only when
the skill is installed in the Runtime catalog and execution environment;
updating the Web container does not change either catalog or pinned environment.
See [Inline visualizations](InlineVisualizations.md)
for the content contract and validation limits.

## Acceptance

Review and verify the complete Desktop candidate before maintainer visual
acceptance. Do not request acceptance after isolated primitive replacements.
Pure visual changes use manual inspection; behavior migrations use focused
characterization or regression coverage. Tests observe input, keyboard and
pointer interaction, focus, state transitions, async recovery and resource
cleanup rather than former source names or incidental pixel values.

Run Desktop application/test type checks, source lint, the complete UI suite
and a production renderer build. Validate affected Electron host and licensing
checks. Verify the Web default adapter still works without migrating Web UI.
Reconcile against the maintainer's refreshed baseline before merge. Preserve
the primary checkout and independently review changes within the candidate.

## Upstream references

- [shadcn styles and component bases](https://ui.shadcn.com/docs/changelog/2025-12-shadcn-create)
- [Base UI](https://base-ui.com/react/overview/quick-start)
- [Motion](https://motion.dev/docs/react)
- [react-resizable-panels](https://github.com/bvaughn/react-resizable-panels)
- [dnd-kit](https://github.com/clauderic/dnd-kit)
- [Zustand](https://github.com/pmndrs/zustand)

### Workspace tool tabs and conversation rhythm

Both sidebars share one Motion timing and easing definition. Right-pane visibility animates through the panel library’s public layout API; manual resizing remains immediate, while interruption and reduced-motion changes settle at the latest requested visibility.

The preview uses one tab strip. Its plus creates a New tab page backed by the existing per-owner Zustand store. Tool selection replaces that launcher or focuses an existing view; closed launchers reject late results. Opening the page does not read the terminal catalog or create a process. Existing terminal discovery is explicit, and a create retry preserves its operation identity within the authoritative service instance. Closing a terminal view still detaches without ending its process; ending it is a separate menu action.

xterm uses application color roles and the existing code font. Theme/font changes refit its existing buffer and connection through FitAddon. Conversation row padding belongs to the measured virtual row, rather than accumulated margins and invisible action-row height. Process details stay compact; completed answers have copy and optional authoritative completion time; eligible latest user inputs retain their existing rewrite transaction.
