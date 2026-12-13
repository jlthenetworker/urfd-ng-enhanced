"""Host-side checks for the two dedicated approved-update sandbox identities."""
import grp
import os
import pwd

GIT = 'urf-update-git'
BUILD = 'urf-update-build'
NON_LOGIN = ('/usr/sbin/nologin', '/sbin/nologin', '/usr/bin/false', '/bin/false')


class Refused(RuntimeError):
    pass


def account(name):
    if name not in (GIT, BUILD):
        raise Refused('Unknown approved update sandbox identity')
    try:
        pair = tuple(pwd.getpwnam(user) for user in (GIT, BUILD))
        all_users = pwd.getpwall()
        if len({item.pw_uid for item in pair}) != 2 or len({item.pw_gid for item in pair}) != 2:
            raise Refused('Approved update sandboxes must have separate user and group IDs')
        for user, item in zip((GIT, BUILD), pair):
            group = grp.getgrgid(item.pw_gid)
            if (item.pw_name != user or item.pw_uid <= 0 or item.pw_gid <= 0 or
                    item.pw_shell not in NON_LOGIN or group.gr_name != user or
                    set(group.gr_mem) - {user} or
                    set(os.getgrouplist(user, item.pw_gid)) != {item.pw_gid} or
                    any(other.pw_name != user and
                        (other.pw_uid == item.pw_uid or other.pw_gid == item.pw_gid) for other in all_users)):
                raise Refused('Approved update sandboxes require dedicated non-login accounts without extra groups')
        selected = pair[0 if name == GIT else 1]
        return selected.pw_uid, selected.pw_gid
    except (KeyError, OSError):
        raise Refused('Dedicated approved update sandbox accounts or groups are unavailable') from None
