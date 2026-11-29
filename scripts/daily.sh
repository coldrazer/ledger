#!/usr/bin/env bash
# Daily duties, no Claude needed. Safe to run any time; nothing here deletes data.
#   1. pick up new files from watched folders and email, and read them
#   2. run whatever is waiting in the queue
#   3. back up (database + files) and restore the backup into a scratch copy to prove it works
#   4. check the audit chain
#   5. show what retention *would* remove (it never removes anything here; see monthly.sh)
source "$(dirname "${BASH_SOURCE[0]}")/_common.sh"
step "Import from folders and email"           rl import
step "Read and run whatever is queued"         rl jobs drain
step "Back up and prove the backup restores"    rl backup --full --verify
step "Check the audit chain"                    rl audit
step "Retention preview (nothing removed)"      rl retention
step "Queue status"                             rl jobs
finish
