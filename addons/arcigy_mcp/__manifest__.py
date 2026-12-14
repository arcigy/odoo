{
    "name": "Arcigy – Claude MCP",
    "version": "19.0.1.0.0",
    "summary": "Remote MCP server for Claude (claude.ai, mobile, Desktop, Claude Code) with Odoo sign-in, a journal and owner confirmation for sensitive actions",
    "category": "Productivity",
    "license": "LGPL-3",
    "author": "Arcigy",
    "depends": ["mail", "web", "account", "arcigy_client_crm"],
    "data": [
        "security/security.xml",
        "security/ir.model.access.csv",
        "views/mcp_views.xml",
        "views/mcp_templates.xml",
        "data/mcp_data.xml",
    ],
    "post_init_hook": "post_init_hook",
    "application": False,
    "installable": True,
}
