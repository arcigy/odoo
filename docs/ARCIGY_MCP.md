# Claude MCP v Odoo (`arcigy_mcp`)

Claude (claude.ai, mobil, Claude Desktop, Claude Code) pracuje s firemným Odoo cez jeden vzdialený MCP server,
ktorý beží priamo v Odoo. Nie je to samostatná appka na CapRoveri.

- Adresa connectora: `https://arcigy-odoo.178.104.175.242.sslip.io/mcp`
- Prihlásenie: bežné Odoo prihlásenie (heslo + 2FA), potom stránka „Povoliť Claude prístup k Odoo?“.
- Claude koná pod kontom, ktoré povolilo prístup, s jeho právami. Pripájať smie len člen skupiny
  „Claude MCP: smie pripojiť Claude“ (po inštalácii len Administrator).
- V Odoo menu **Claude MCP**: Denník (každé volanie), Potvrdenia (citlivé akcie s kódmi), Pripojenia (odvolanie).

## Pripojenie

**claude.ai (a tým aj mobil a Claude Desktop):** Nastavenia → Connectors → Add custom connector →
názov `Arcigy Odoo`, URL vyššie → Add → Connect → prihlásiť sa do Odoo → Povoliť. Connector sa objaví
v mobilnej appke aj v Claude Desktop s rovnakým účtom.

**Claude Code na inom počítači:**

```bash
claude mcp add --transport http --scope user arcigy-odoo https://arcigy-odoo.178.104.175.242.sslip.io/mcp
```

Potom v Claude Code `/mcp` → arcigy-odoo → Authenticate (otvorí prehliadač s Odoo prihlásením).

## Nástroje

| Nástroj | Čo robí |
|---|---|
| `odoo_prehlad` | oblasti Odoo, polia a tlačidlá modelu, hľadanie modelu |
| `odoo_hladaj` | hľadanie, počty, súčty po skupinách |
| `odoo_citaj` | záznamy s históriou, aktivitami a prílohami |
| `odoo_vytvor`, `odoo_uprav` | bežné záznamy hneď; citlivé časti cez potvrdenie |
| `odoo_akcia` | tlačidlá a metódy (mazanie, posielanie, zaúčtovanie cez potvrdenie) |
| `odoo_poznamka` | interná poznámka a aktivita |
| `odoo_kanal` | Discuss: zoznam, čítanie, správa do interného kanála |
| `odoo_priloha` | čítanie a nahranie prílohy |
| `arcigy_klient` | klient Arcigy: MRR, dlhy, faktúry, používanie, hlásenia |
| `arcigy_faktura` | návrh faktúry cez sprievodcu; zaúčtovanie a poslanie len cez potvrdenie |
| `odoo_potvrd` | vykoná pripravenú citlivú akciu po áno vlastníka |

## Pravidlá

- Citlivé akcie (zaúčtovanie faktúry, e-mail alebo správa mimo firmy, mazanie, archivácia, nastavenia,
  používatelia a práva, účtovné záznamy) vrátia náhľad a 6-miestny kód. Vykoná ich až `odoo_potvrd`,
  kód platí 30 minút a raz, len pre toho istého používateľa.
- Každý nepotvrdený zápis beží v savepointe so zadržanou poštou. Ak by poslal e-mail mimo firmy, spustil
  kampaň alebo zmenil zaúčtované doklady, vráti sa späť a zmení sa na žiadosť o potvrdenie.
- Faktúry klientom Arcigy vznikajú len cez sprievodcu (1 faktúra za mesiac, číslovanie, schválený e-mail).
- Heslá, kľúče, tokeny a čísla účtov MCP nevracia; tokeny connectora a API kľúče sú pre MCP nedostupné.
- Tokeny: prístup 1 hodina, obnovenie 30 dní s rotáciou; opakované použitie starého obnovovacieho tokenu
  odvolá celé pripojenie. V databáze sú len ich hashe.
