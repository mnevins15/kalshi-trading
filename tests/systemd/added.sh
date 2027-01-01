# Sourced by update_path.sh, review_update.sh and check_update.sh (REPO and at() are theirs). Never run by itself.
#
# What the set-up of later commits puts on a server besides the files every commit installs: the watcher's four units
# and the file that makes the folder of this boot's permissions, each as "installed=source", and the user kt-watch. A
# commit that has no such source installs none of it, and on a rollback removes none of it.
ADDED="/etc/tmpfiles.d/kt.conf=deploy/systemd/tmpfiles-kt.conf"
for n in kt-watch.service kt-watch-facts@.service kt-watch-stop@.path kt-watch-stop@.service; do ADDED="$ADDED /etc/systemd/system/$n=deploy/systemd/$n"; done
one_line()   { printf '%s\n' "$@" | tr ' ' '\n' | grep . | sort -u | tr '\n' ' ' | sed 's/ $//'; }     # words, sorted, each once
added_has()  { at "$1" "$2" > /dev/null 2>&1; }                                           # commit $1 has the file $2
# (grep reads to the end: with -q it would stop at the first match, and under pipefail the sudo in at() then fails for the closed pipe.)
added_user() { at "$1" deploy/bootstrap.sh 2> /dev/null | grep ' kt-watch:/nonexistent' > /dev/null; }      # its set-up makes the user
added_snap() {      # for snap(): each of them, there (owner, mode, contents) or absent
    local pair f
    for pair in $ADDED; do
        f=${pair%%=*}
        if [ -e "$f" ]; then stat -c '%a %U:%G %n' "$f"; sha256sum "$f"; else echo "absent $f"; fi
    done
    if getent passwd kt-watch > /dev/null; then echo "user with $(getent passwd kt-watch | cut -d: -f6,7): kt-watch"; else echo "absent: kt-watch"; fi
}
added_by() {        # added_by FROM TO: what changes among them when TO's set-up runs on a server FROM's had set up
    local pair
    for pair in $ADDED; do
        added_has "$2" "${pair#*=}" || continue
        sudo -u kt-deploy -H git -C "$REPO" diff --quiet "$1" "$2" -- "${pair#*=}" || echo "${pair%%=*}"
    done
    ! added_user "$2" || added_user "$1" || echo kt-watch
}
added_left() {      # added_left FROM TO: what a rollback from TO to FROM leaves behind, because FROM's set-up does not know it
    local pair
    for pair in $ADDED; do ! added_has "$2" "${pair#*=}" || added_has "$1" "${pair#*=}" || echo "${pair%%=*}"; done
    ! added_user "$2" || added_user "$1" || echo kt-watch
}
added_of() {        # added_of COMMIT: the pairs among them that this commit has, for all_from
    local pair
    for pair in $ADDED; do ! added_has "$1" "${pair#*=}" || echo "$pair"; done
}
added_off() {       # after an update to a commit that has them: the watcher is off, and no permission is in force
    is "$(systemctl is-enabled kt-watch.service 2> /dev/null) $(systemctl is-active kt-watch.service 2> /dev/null) $(systemctl list-units --all --no-legend 'kt-watch*' 2> /dev/null | wc -l)" "disabled inactive 0" \
        && is "$(stat -c '%a %U:%G' /run/kt-permit) $(ls -A /run/kt-permit | wc -l)" "2750 kt:kt 0" \
        && is "$(/usr/local/bin/kt permit status 2> /dev/null | grep -c '"open": false')" 5
}
