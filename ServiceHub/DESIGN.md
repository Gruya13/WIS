# DESIGN.md — WIS Service Precision Design System (Dark + Light)

Zero-dependency HTML5, CSS3 i Vanilla JS sistem dizajna za **ServisHub Web Dashboard**. Predviđen za 100% offline rad u servisnoj LAN mreži (bez eksternih CDN fontova, skripti ili ikonica).

## 1. Principi
- **Precision Dark + Light:** Tamna tema (`data-theme="dark"`) je podrazumevana za servisni pult; svetla tema (`data-theme="light"`) je prilagođena jakom dnevnom svetlu i prezentaciji klijentima.
- **0 emoji karaktera:** Sva vizuelna simbolika koristi isključivo oštre inline SVG ikonice (`stroke-width: 1.6px`) preko `window.WIS_ICONS` i `WIS.icon(name, size)`.
- **Tabularni brojevi:** `font-variant-numeric: tabular-nums` obavezno na svim metrikama, temperaturama, procentima, veličinama, trajanju i satovima.
- **Bez lažnog zelenog:** Nepoznata ili neproverena stanja (npr. Autopilot `NIJE_PROVERENO`, nepotvrđeno hlađenje) prikazuju se kao `warning` ili `neutral`, nikada kao `success`.
- **Desktop + mobilna ergonomija:** Sklopivi sidebar na desktopu, donja navigacija na `< 900px`, dodirni ciljevi >= 40px, i automatsko pretvaranje tabela u kartice bez horizontalnog overflow-a.

## 2. Tokeni Boja (`static/css/tokens.css`)

| Token | Dark (`[data-theme="dark"]`) | Light (`[data-theme="light"]`) | Namena |
| :--- | :--- | :--- | :--- |
| `--bg-canvas` | `#0A0D12` | `#F4F6F9` | Pozadina aplikacije |
| `--bg-surface` | `#11161F` | `#FFFFFF` | Sidebar, kartice, paneli, drawer |
| `--bg-elevated` | `#171E2B` | `#F8FAFC` | Header-i, gauge kartice, modali |
| `--border` | `#232C3D` | `#DCE3EC` | Primarne 1px linije i granice |
| `--text-primary` | `#F1F5F9` | `#0F172A` | Naslovi i glavni tekst |
| `--text-secondary` | `#94A3B8` | `#475569` | Opisni tekst, labele, metapodaci |
| `--accent` | `#38BDF8` | `#0284C7` | Aktivni tabovi, primarne akcije |
| `--success` | `#10B981` | `#059669` | Spremno, završeno, potvrđeno |
| `--warning` | `#F59E0B` | `#D97706` | Pažnja, ručna provera, upozorenje |
| `--danger` | `#EF4444` | `#DC2626` | Kvar, Autopilot blokada, kritično |
| `--violet` | `#A78BFA` | `#7C3AED` | Sekundarni akcent (analitika/tagovi) |

## 3. Tipografija
- `--font-sans`: sistemski sans stek (`-apple-system, BlinkMacSystemFont, "Segoe UI", "Inter", Roboto, ...`)
- `--font-mono`: sistemski monospace stek (`ui-monospace, "Cascadia Code", "JetBrains Mono", ...`)
- Osnovna veličina: `14px`, ritam `4px` (`--space-1` .. `--space-8`), radijusi `4/6/10/14px` i `9999px` pill.

## 4. Arhitektura Layout-a (`static/css/layout.css`)
- **Desktop (`> 900px`):**
  - Levi sklopivi sidebar (`248px` proširen, `68px` skupljen) sa 6 sekcija: `Flota`, `Kartoni`, `Drajveri`, `Zakrpe`, `WIS Mediji`, `Analitika`.
  - Lepljivi topbar (`60px`) sa naslovom sekcije, LAN satom, prekidačem teme i dugmetom za Admin sesiju.
  - Klizni Cockpit Drawer (`#cockpit-drawer`, širina `740px` desno) sa 5 tabova: `Pregled`, `Logovi`, `Komande`, `Karton`, `Istorija`.
- **Tablet i mobilni (`<= 900px`, `<= 640px`):**
  - Sidebar se sakriva, aktivira se fiksna donja navigacija (6 ikonica, visina `64px` + `safe-area-inset-bottom`).
  - Cockpit drawer zauzima `100vw` preko celog ekrana.
  - `.data-table` prelazi u kartični prikaz koristeći `td[data-label]`.

## 5. Komponente (`static/css/components.css`)
- **Dugmad:** `.btn`, `.btn-primary`, `.btn-secondary`, `.btn-ghost`, `.btn-success`, `.btn-warning`, `.btn-warning-solid`, `.btn-danger`, `.btn-danger-solid`, `.btn-sm`, `.btn-lg`, `.btn-icon`.
- **Bedževi:** `.badge` + `-accent`, `-success`, `-warning`, `-danger`, `-violet`, `-neutral`.
- **Kontejneri:** `.kpi-grid`/`.kpi-card`, `.panel`, `.card-grid`/`.device-card`, `.table-wrap`/`.data-table`, `.kv-grid`/`.kv-item`, `.gauge-grid`/`.gauge-card`, `.callout`, `.dropzone`, `.empty-state`, `.skeleton`.
- **Telemetrija:** `.phase-stepper` (6 faza), `.progress-track`/`.progress-fill`, `.mirror-frame`, `.terminal-box`/`.log-line`, `.chart-box`/`.chart-svg`.
- **Modali (tačno 3 globalna):** `#admin-token-modal`, `#command-confirm-modal`, `#screen-fullscreen-modal`.
- **Print Sertifikat (`@media print`):** `#print-certificate-root` sa klasama `.cert-page`, `.cert-header`, `.cert-verdict`, `.cert-section`, `.cert-grid`, `.cert-table`, `.cert-footer` (čist beli A4 dokument, sakriva kompletan app shell).

## 6. Bezbednost i Pristupačnost
- Zabranjen `window.prompt`; 401 odgovori otvaraju `#admin-token-modal` kroz Promise tok u `WIS.adminFetch()`.
- Token se čuva isključivo u `sessionStorage['servisHubAdminToken']` i šalje preko `X-ServisHub-Token`.
- Svi dinamički stringovi prolaze kroz `WIS.escapeHtml()` pre ubacivanja u DOM.
- Fokus ring (`:focus-visible`), `role="dialog"`, `aria-modal`, `Escape` zatvaranje i `aria-live="polite"` za toast obaveštenja.

## 7. Z-Index Skala
- Topbar: `40` | Sidebar: `50` | Mobilna navigacija: `60`
- Cockpit backdrop: `100` | Cockpit drawer: `110`
- Modali: `200` | Fullscreen ogledalo: `250` | Toastovi: `300`
