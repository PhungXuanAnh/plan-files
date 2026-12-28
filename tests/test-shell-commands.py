"""What the gates conclude from a shell command: a read, a known change, a detached job, or nothing."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/plan-files/scripts"))
from session_runtime import classifier

READS = (
    "git -C repo branch -vv | head -3", "git remote -v", "git stash list", "git config user.name", "git blame a.py",
    "ps aux --sort=-rss", "test -f a && [ -d b ]", "docker compose -f a.yml logs api", "kubectl -n prod get pods",
    "gh run view 5 --log", "gh api repos/o/r/pulls", "aws ec2 describe-instances", "systemctl status nginx",
    "sed -n '/a/,/b/p; s/x/y/g' f", "awk '$3 > 5 {print $1 \"|\" $2}' f", "sort -k2 f", "crontab -l",
    "git tag -n --sort=-v:refname", "git remote -v show origin", "mount", "(cd repo && git log -3)", "while read line; do echo \"$line\"; done < f", "find . -name '*.py' -exec grep -n x {} \\;",
)
CHANGES = (
    "git push", "cd repo && git -c user.name=x commit -m y", "git branch -D old", "git branch -v new", "git tag v1", "git config user.name x", "git stash",
    "git reset --hard", "find . -delete", "find . -exec rm {} +", "ls | xargs -n 1 rm", "sudo systemctl restart nginx",
    "kubectl -n prod delete pod x", "docker compose -f a.yml up -d", "helm upgrade x y", "terraform apply",
    "gh pr merge 1", "gh api -X DELETE x", "aws --profile p ec2 terminate-instances", "npm publish",
    "python3 -m pip install x", "curl -XDELETE http://x", "psql -c 'select 1; drop table x'", "redis-cli FLUSHALL",
    "bash -c 'git push'", "ssh -i key prod 'systemctl stop x'", "echo $(git push)", "echo it's; git push",
)
# Neither proven harmless nor known to change anything.
UNKNOWN = (
    "python3 migrate.py", "curl -X POST http://x/graphql -d q", "sleep 60", "sort -o out in", "sed 's/a/b/w out' f",
    "awk '{print > \"out\"}' f", "date -s 2020-01-01", "git log --output=x", "git -c core.pager=x log", "rg --pre x y",
    "docker exec api ls", "npm run list", "nohup cat f", "git clean -nd", "sed -l 5 'w out' f", "npm install --help",
    "awk '/\"/ {print > \"out\"}' f", "find . | xargs git log", "kubectl delete pod x --dry-run=client", "psql -c 'select updated from t'", "uniq in out",
)
JOINED = ("make a & make b & wait", "(make a > a.log) & (make b > b.log) & wait; echo done", "make a && make b",
          "for i in 1 2; do make $i & done; wait")
DETACHED = ("make a &", "make a & make b && wait", "make a & wait | tail", "(make a &); wait", "nohup make a & wait",
            "make a & wait; make b &", "make a & wait $!")


class ShellCommands(unittest.TestCase):
    def test_reads_changes_and_unknown_commands(self):
        module = classifier()
        for commands, read_only, changes in ((READS, True, False), (CHANGES, False, True), (UNKNOWN, False, False)):
            for command in commands:
                with self.subTest(command=command):
                    call = {"tool_name": "Bash", "tool_input": {"command": command}}
                    self.assertEqual(module.is_read_only_call(call), read_only)
                    self.assertEqual(bool(module.system_change(command)), changes)

    def test_only_an_unconditional_bare_wait_joins_background_jobs(self):
        module = classifier()
        for commands, detached in ((JOINED, False), (DETACHED, True)):
            for command in commands:
                with self.subTest(command=command):
                    self.assertEqual(module.leaves_detached_job(command), detached)


if __name__ == "__main__":
    unittest.main()
