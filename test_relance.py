"""Tests de la relance groupée : aucune session lancée, aucun appel à GitHub, aucun arrêt."""
import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import claude_quota as q
import relance

LUNDI_SOIR = datetime(2026, 12, 21, 21, 0).timestamp()
MARDI_7H = datetime(2026, 12, 22, 7, 0).timestamp()


class FauxClaude:
    """Session qui finit seule après `duree` secondes simulées."""

    def __init__(self, test, cmd, **options):
        self.test, self.cmd, self.options, self.pid, self.returncode = test, cmd, options, 4242, None
        self.debut = test.maintenant
        self.fin = self.debut + test.duree
        self.stdin = mock.Mock()
        options["stdout"].write(json.dumps({"result": "Fait."}))
        test.lances.append(self)

    def poll(self):
        if self.test.maintenant >= self.fin:
            self.returncode = 0
        return self.returncode


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name)
        self.maintenant, self.duree = LUNDI_SOIR, 600
        self.lances, self.arretes, self.notifs, self.github = [], [], [], []
        self.quota = lambda t: True
        for nom, valeur in {"DONNEES": self.d, "JOURNAL": self.d / "journal.log", "COUPEES": self.d / "coupees.json",
                            "QUOTA": self.d / "quota.json", "TRANSCRIPTS": self.d / "projects",
                            "REGISTRE": self.d / "registre", "processus": lambda: {},
                            "notifier": lambda titre, texte, **k: self.notifs.append((texte, k))}.items():
            self.remplacer(q, nom, valeur)
        self.remplacer(relance.time, "time", lambda: self.maintenant)
        self.remplacer(relance.time, "sleep", self.dormir)
        self.remplacer(relance.subprocess, "Popen", lambda cmd, **k: FauxClaude(self, cmd, **k))
        self.remplacer(relance.subprocess, "run", mock.Mock(side_effect=AssertionError("commande inattendue")))
        self.remplacer(relance, "arreter", self.arretes.append)
        self.remplacer(relance, "travaux_github", lambda: self.github)
        self.remplacer(relance, "preparer_worktree", lambda t: self.d)
        self.mesurer()

    def remplacer(self, objet, nom, valeur):
        p = mock.patch.object(objet, nom, valeur)
        p.start()
        self.addCleanup(p.stop)

    def mesurer(self):
        q.ecrire_json(q.QUOTA, {"mesure_le": self.maintenant, "relance_possible": self.quota(self.maintenant),
                                "resume": "5 h à 10 %"})

    def dormir(self, s):
        self.maintenant += s
        self.mesurer()

    def liste(self, *sessions):
        q.ecrire_json(q.COUPEES, {"coupee_le": "x", "raison": "x", "reset_5h": 0, "annonce_prete_le": None,
                                  "annoncee_par": None, "sessions": [
                                      {"id": i, "nom": i, "dossier": str(self.d), "type": "CLI", "occupee": occupee,
                                       "coupee_le": "2026-12-21T20:00:00", "relancee_le": relancee}
                                      for i, occupee, relancee in sessions]})

    def etat(self):
        return {s["id"]: s for s in json.loads(q.COUPEES.read_text(encoding="utf-8"))["sessions"]}

    def ids(self):
        return [p.cmd[3] for p in self.lances]


class Heure(unittest.TestCase):
    def test_lecture(self):
        self.assertEqual(relance.lire_heure("mardi-7h", LUNDI_SOIR), MARDI_7H)
        self.assertEqual(relance.lire_heure("7h", LUNDI_SOIR), MARDI_7H)
        self.assertEqual(relance.lire_heure("21h30", LUNDI_SOIR), LUNDI_SOIR + 1800)
        self.assertEqual(relance.lire_heure("lundi-20h", LUNDI_SOIR), LUNDI_SOIR + 7 * 86400 - 3600)
        for faux in ("demain", "25h", "7h75", ""):
            with self.assertRaises(ValueError):
                relance.lire_heure(faux, LUNDI_SOIR)


class Relance(Base):
    def test_sessions_puis_github_une_par_une(self):
        self.liste(("attente", False, None), ("occupee", True, None), ("deja", True, "2026-12-21T20:30:00"))
        self.github = [{"nom": "PR a/b#1", "consigne": "finis"}]
        relance.suivre(MARDI_7H)
        self.assertEqual(self.ids()[:2], ["occupee", "attente"])
        self.assertEqual([p.cmd[2] for p in self.lances], ["--resume", "--resume", "--session-id"])
        for avant, apres in zip(self.lances, self.lances[1:]):
            self.assertGreaterEqual(apres.debut, avant.fin)
        self.assertEqual(self.arretes, [])
        self.assertTrue(all(s["relancee_le"] for s in self.etat().values()))
        self.assertIn("plus rien à faire", self.notifs[0][0])
        self.assertEqual(self.notifs[0][1], {"escalade": False})

    def test_deuxieme_relance_ne_reprend_pas_les_memes(self):
        self.liste(("a", True, None))
        relance.suivre(MARDI_7H)
        relance.suivre(MARDI_7H)
        self.assertEqual(self.ids(), ["a"])

    def test_arret_au_seuil_garde_le_reste_dans_la_liste(self):
        self.liste(("a", True, None), ("b", True, None), ("c", True, None))
        self.quota = lambda t: t < LUNDI_SOIR + 900
        relance.suivre(MARDI_7H)
        self.assertEqual((self.ids(), len(self.arretes)), (["a", "b"], 1))
        self.assertTrue(self.etat()["a"]["relancee_le"])
        self.assertIsNone(self.etat()["b"]["relancee_le"])
        self.assertIsNone(self.etat()["c"]["relancee_le"])

    def test_arret_a_l_heure(self):
        self.liste(("a", True, None))
        self.duree = 10 ** 9
        relance.suivre(MARDI_7H)
        self.assertEqual(len(self.arretes), 1)
        self.assertIn("heure atteinte", self.notifs[0][0])

    def test_travail_github_interrompu_rejoint_la_liste(self):
        self.github = [{"nom": "PR a/b#1", "consigne": "finis"}]
        self.duree = 10 ** 9
        relance.suivre(MARDI_7H)
        (s,) = self.etat().values()
        self.assertEqual((s["nom"], s["relancee_le"], s["id"]), ("PR a/b#1", None, self.ids()[0]))
        self.assertIn("PR a/b#1 (CLI", q.decrire(s))

    def test_attend_que_le_quota_redescende(self):
        self.liste(("a", True, None))
        self.quota = lambda t: t > LUNDI_SOIR + 3600
        self.mesurer()
        relance.suivre(MARDI_7H)
        self.assertEqual(self.ids(), ["a"])
        self.assertGreater(self.lances[0].debut, LUNDI_SOIR + 3600)

    def test_sonde_muette_rien_n_est_lance(self):
        self.liste(("a", True, None))
        self.maintenant += 11 * 60  # la mesure n'est plus fraîche
        with contextlib.redirect_stdout(io.StringIO()) as sortie:
            self.assertEqual(relance.lancer("mardi-7h", True), 1)
        self.assertIn("trop vieille", sortie.getvalue())
        relance.suivre(MARDI_7H)
        self.assertEqual(self.lances, [])

    def test_session_rouverte_a_la_main_sautee(self):
        self.liste(("a", True, None))
        (q.TRANSCRIPTS / "p").mkdir(parents=True)
        f = q.TRANSCRIPTS / "p" / "a.jsonl"
        f.write_text("{}")
        os.utime(f, (LUNDI_SOIR, LUNDI_SOIR))
        relance.suivre(MARDI_7H)
        self.assertEqual(self.lances, [])

    def test_garde_fous_de_la_commande(self):
        self.liste(("a", True, None))
        relance.suivre(MARDI_7H)
        p = self.lances[0]
        self.assertIn("--strict-mcp-config", p.cmd)
        self.assertEqual(p.cmd[p.cmd.index("--permission-mode") + 1], "auto")
        self.assertIn("Bash(gh pr merge *)", p.cmd)
        self.assertFalse(any("dangerously" in a for a in p.cmd))
        self.assertEqual(p.options["env"]["GIT_CONFIG_KEY_0"], "core.hooksPath")


class GitHub(unittest.TestCase):
    PR = {"isDraft": False, "mergeable": "MERGEABLE", "reviewDecision": "", "statusCheckRollup": [],
          "author": {"login": "moi"}, "isCrossRepository": False, "title": "t"}

    def test_choix_des_travaux(self):
        prs = [self.PR | {"number": 1, "headRefName": "ticket-46-moteurs"},
               self.PR | {"number": 2, "headRefName": "x", "mergeable": "CONFLICTING"},
               self.PR | {"number": 3, "headRefName": "y", "isDraft": True, "author": {"login": "autre"}},
               self.PR | {"number": 4, "headRefName": "z", "statusCheckRollup": [{"conclusion": "FAILURE"}]}]
        issues = [{"number": 46, "title": "a", "labels": []}, {"number": 4, "title": "b", "labels": []},
                  {"number": 5, "title": "c", "labels": [{"name": relance.LABEL_BLOQUE}]}]
        reponses = {"api": {"login": "moi"}, "pr": prs, "issue": issues}
        with mock.patch.object(relance, "commande_json", lambda *c: reponses[c[1]]), \
                mock.patch.object(relance, "depots_locaux", lambda: {"moi/a": Path("a"), "tiers/b": Path("b")}):
            noms = [t["nom"] for t in relance.travaux_github()]
        self.assertEqual(noms, ["PR moi/a#2", "PR moi/a#4", "issue moi/a#4"])


class Crochet(unittest.TestCase):
    def test_push_refuse_sur_main_seulement(self):
        """Vrai git, entre deux dépôts temporaires."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                mock.patch.object(q, "DONNEES", Path(tmp)):
            env = relance.environnement()

            def git(*args):
                return subprocess.run(["git", *args], cwd=tmp, env=env, capture_output=True, text=True)
            git("init", "-q", "--bare", "distant.git")
            git("init", "-q", "-b", "main", "local")
            git("-C", "local", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x")
            refuse = git("-C", "local", "push", "../distant.git", "HEAD:refs/heads/main")
            self.assertNotEqual(refuse.returncode, 0)
            self.assertIn("push refuse", refuse.stderr)
            accepte = git("-C", "local", "push", "../distant.git", "HEAD:refs/heads/ticket-1")
            self.assertEqual(accepte.returncode, 0, accepte.stderr)


class Worktree(unittest.TestCase):
    def test_cree_dans_travaux_et_repris_ensuite(self):
        """Vrai git : le worktree va dans TRAVAUX, pas dans DONNEES, et le clone de l'utilisateur ne bouge pas."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            tmp = Path(tmp)

            def git(*args):
                return subprocess.run(["git", *args], cwd=tmp, capture_output=True, text=True, check=True).stdout.strip()
            git("init", "-q", "-b", "main", "distant")
            git("-C", "distant", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x")
            git("clone", "-q", "distant", "clone")
            travail = {"nom": "issue a/b#1", "clone": tmp / "clone", "ref": "main"}
            with mock.patch.object(relance, "TRAVAUX", tmp / "autre-disque" / "travaux"), \
                    mock.patch.object(q, "DONNEES", tmp / "donnees"):
                dossier = relance.preparer_worktree(travail)
                self.assertEqual(dossier, tmp / "autre-disque" / "travaux" / "issue-a-b-1")
                self.assertEqual(git("-C", str(dossier), "rev-parse", "HEAD"), git("-C", "distant", "rev-parse", "HEAD"))
                self.assertEqual(git("-C", str(dossier), "branch", "--show-current"), "")
                self.assertEqual(git("-C", "clone", "branch", "--show-current"), "main")
                self.assertEqual(relance.preparer_worktree(travail), dossier)
            self.assertFalse((tmp / "donnees").exists())


if __name__ == "__main__":
    unittest.main()
