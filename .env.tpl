# Operator/server/CI secrets manifest: references only, safe to commit.
# Add references only for services owned by the generated project.
# Local operator development may use op run --env-file=.env.tpl -- <command>.
# Installed consumers use native enrollment or their explicit credential seam.

VERDICT_REVIEWER=op://Verdict/Verdict ENV/VERDICT_REVIEWER

VERDICT_PRODUCTION_OPERATOR_CLIENT_ID=op://Verdict/Verdict ENV/VERDICT_PRODUCTION_OPERATOR_CLIENT_ID
VERDICT_PRODUCTION_OPERATOR_CLIENT_SECRET=op://Verdict/Verdict ENV/VERDICT_PRODUCTION_OPERATOR_CLIENT_SECRET

VERDICT_REHEARSAL_OPERATOR_CLIENT_ID=op://Verdict/Verdict ENV/VERDICT_REHEARSAL_OPERATOR_CLIENT_ID
VERDICT_REHEARSAL_OPERATOR_CLIENT_SECRET=op://Verdict/Verdict ENV/VERDICT_REHEARSAL_OPERATOR_CLIENT_SECRET

VERDICT_REHEARSAL_CLI_CLIENT_ID=op://Verdict/Verdict ENV/VERDICT_REHEARSAL_CLI_CLIENT_ID
VERDICT_REHEARSAL_CLI_CLIENT_SECRET=op://Verdict/Verdict ENV/VERDICT_REHEARSAL_CLI_CLIENT_SECRET
