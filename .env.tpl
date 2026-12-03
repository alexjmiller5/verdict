# Operator/server/CI secrets manifest: references only, safe to commit.
# Add references only for services owned by the generated project.
# Local operator development may use op run --env-file=.env.tpl -- <command>.
# Installed consumers use native enrollment or their explicit credential seam.

VERDICT_PILOT_REVIEWER=op://Verdict/Verdict ENV/VERDICT_PILOT_REVIEWER
