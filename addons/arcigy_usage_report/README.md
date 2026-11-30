# Arcigy používanie appky (`arcigy_usage_report`)

Arcigy Kitchen posiela každý týždeň a každý mesiac report o tom, ako firmy a ich ľudia používajú appku. Doplnok ho uloží a ukáže v Kontakty → **Používanie appky**.

## Čo ukazuje

- **Reporty**: hodiny v appke, sedenia, aktívni ľudia a firmy, DAU/WAU/MAU, stickiness, nové, upravené a dokončené projekty, ponuky, medián hodín do prvej ponuky, minúty na projekt, úspešnosť nástrojov a AI, chyby na sedenie, nové a aktivované firmy, životný cyklus (noví, vracajúci sa, znovu aktívni, odpadnutí). Všetko porovnané s predchádzajúcim obdobím.
- Záložka **Súhrn** (čitateľná aj na mobile): hlavné čísla so šípkami ↑/↓, top firmy, top 10 nástrojov, 5 najmenej úspešných nástrojov (aspoň 5 spustení), MCP/REST nástroje, AI klienti, kohorty, a osobitne interné a testovacie kontá (nie sú v súčtoch).
- Záložky Firmy, Používatelia, Nástroje, MCP/REST, AI klienti, Kohorty. **Riadky**: pivot a graf naprieč reportmi.
- Hodnotu, ktorú appka nevie zmerať (`null`), doplnok nechá prázdnu, nikdy neukáže 0. Ak sa aktivita nemerala, formulár to napíše.
- Firma sa spáruje podľa `Kľúč klienta v aplikácii`, človek podľa `Kľúč používateľa` pod tou firmou. Nespárované ostanú s kľúčom, nič sa nevytvára.

## Prístup

- Vidí len skupina **Správca klientov** (`arcigy_client_crm.group_crm_manager`); bežní používatelia nič.
- Appka posiela report cez JSON-2 `POST /json/2/arcigy.usage.report/arcigy_ingest` ako technický používateľ zo skupiny `arcigy_client_crm.group_crm_ingest` (rovnaký ako pri dennom CRM exporte). Ten nemôže nič priamo zapisovať ani čítať.
- Rovnaký report znova = nič sa nezmení. Rovnaké ID s inými číslami = riadky sa nahradia (staršia kópia novší report neprepíše). Chybný report sa odmietne a zapíše s chybou.

## Inštalácia

Mení produkčné Odoo, preto **len so súhlasom vlastníka a po zálohe**:

```
~/Documents/Codex/arcigy-agenti/setup/install_module.sh arcigy_usage_report
```

Návrat: odinštalovať doplnok (Aplikácie → Arcigy používanie appky → Odinštalovať). Zmažú sa len reporty tohto doplnku, CRM dáta ostanú.

## Nastavenia (Nastavenia → Technické → Systémové parametre)

| Parameter | Predvolené | Význam |
|---|---|---|
| `arcigy_usage_report.channel` | `ranný-prehľad` | Kanál v Diskusii, kam OdooBot pošle krátky súhrn nového reportu. Ak kanál neexistuje, nič sa nepošle. |
| `arcigy_usage_report.post_environments` | `prod` | Pre ktoré prostredia appky sa súhrn posiela (čiarkou oddelené). |
