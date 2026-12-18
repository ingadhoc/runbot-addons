{
    "name": "Runbot Upgrade",
    "summary": "Odoo upgrade pipeline in runbot",
    "author": "ADHOC SA",
    "website": "https://www.adhoc.com.ar",
    "category": "Website",
    "version": "19.0.1.2.0",
    "depends": ["runbot"],
    "data": [
        "security/ir.model.access.csv",
        "data/ir_cron_data.xml",
        "data/runbot_build_config_data.xml",
        "views/runbot_upgrade_request_views.xml",
    ],
    "license": "AGPL-3",
    "installable": True,
}
