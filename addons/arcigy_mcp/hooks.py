def post_init_hook(env):
    """The owner (Administrator) may connect Claude; nobody else until the owner adds them to the group."""
    group = env.ref("arcigy_mcp.group_mcp_user")
    admin = env.ref("base.user_admin", raise_if_not_found=False)
    if admin:
        admin.write({"group_ids": [(4, group.id)]})
