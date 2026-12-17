# FindEnergyRates MCP Server

Free US electricity rates for AI assistants: compare current home electricity plans, check a quoted rate against what's available, and find your utility by ZIP code. Read-only, no sign-in.

This is the source of the public, read-only MCP server at:

```
https://findenergyrates.com/mcp/public
```

Transport: Streamable HTTP (stateless, JSON responses). No API key.

## Connect

Add it as a remote MCP server (custom connector) in any MCP client that supports Streamable HTTP, using the URL above. For example, in Claude Code:

```
claude mcp add --transport http findenergyrates https://findenergyrates.com/mcp/public
```

Registry name: `com.findenergyrates/electricity-rates` ([registry/server.json](registry/server.json)).

## Tools

All tools are read-only. Nothing here writes, enrolls, submits or quotes a bill.

| Tool | What it does |
|---|---|
| `electricity_find_utility_by_zip` | The electric utility (or utilities) serving a US ZIP code |
| `electricity_list_utilities` | Utilities we cover in a state, with plan counts |
| `electricity_search_plans` | Current plans for a state and utility, ranked by price (up to 5) |
| `electricity_get_price_to_compare` | The utility's price to compare, in states that publish one |
| `electricity_compare_my_plan` | The rate on your bill compared with current plans |
| `electricity_estimate_annual_cost` | A year of cost on current plans from your own usage |
| `electricity_about` | Coverage, ranking method, data freshness and how to cite |

Typical flow: ZIP code, then utility, then plans, and in states that have one, the utility's price to compare.

Rates are in cents per kWh. Plans are ranked by price only. FindEnergyRates is a registered broker in Texas only (PUCT registration BR250242); outside Texas, results are listings of published offers. Plans that pay FindEnergyRates on enrollment are marked `referral: true`, which never affects ranking.

## Limits

20 tool calls per minute and 300 per day per address; past that the server returns HTTP 429.

## Running it yourself

The server reads from a Postgres database holding FindEnergyRates' published plan views, so this code is mostly useful as a reference. To run it against your own copy of those views:

```
pip install -r requirements.txt
cp .env.example .env   # then fill in FER_MCP_PUBLIC_DB_URL
uvicorn main:app --host 127.0.0.1 --port 8007
```

It binds to 127.0.0.1 and is meant to sit behind a reverse proxy.

## Links

- For assistants: https://findenergyrates.com/mcp-for-assistants
- Developers: https://findenergyrates.com/developers/mcp
- Privacy: https://findenergyrates.com/privacy
- Terms: https://findenergyrates.com/terms
- Commercial use, bulk data or a provider report: support@findenergyrates.com
