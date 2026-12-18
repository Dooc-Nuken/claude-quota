"""Tests sans sonde, sans notification et sans coupure : tout effet de bord est remplacé. `python -m unittest`"""
import contextlib
import io
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import claude_quota as q

MARDI = datetime(2026, 12, 22, 7, 0).timestamp()  # reset hebdo
VENDREDI_SOIR = datetime(2026, 12, 18, 19, 36).timestamp()
DESKTOP = r"C:\Program Files\WindowsApps\Claude_1.0_x64\app\Claude.exe"
PROCS = {
    10: (1, DESKTOP, "claude"),
    11: (10, DESKTOP, "claude --type=renderer"),
    20: (1, str(q.CLAUDE), "claude"),
    30: (1, r"C:\Python314\pythonw.exe", f'pythonw "{q.JARVIS}"'),
    31: (30, str(q.CLAUDE), "claude -p"),
    40: (1, r"C:\Windows\explorer.exe", "explorer"),
}


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        self.maintenant = VENDREDI_SOIR
        self.notifs, self.taskkill, self.reponse = [], [], None
        self.remplacer(q, "DONNEES", d)
        self.remplacer(q, "JOURNAL", d / "journal.log")
        self.remplacer(q, "ETAT", d / "etat.json")
        self.remplacer(q, "HISTORIQUE", d / "historique_hebdo.json")
        self.remplacer(q, "processus", lambda: PROCS)
        self.remplacer(q, "notifier", lambda titre, texte: self.notifs.append((titre, texte)) or True)
        self.remplacer(q.subprocess, "run", self.faux_run)
        self.remplacer(q.time, "time", lambda: self.maintenant)

    def remplacer(self, objet, nom, valeur):
        p = mock.patch.object(objet, nom, valeur)
        p.start()
        self.addCleanup(p.stop)

    def faux_run(self, cmd, **_):
        if cmd[0] == "taskkill":
            self.taskkill.append({int(a) for a in cmd if a.isdigit()})
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[0] == str(q.CLAUDE):
            return SimpleNamespace(stdout=self.reponse)
        raise AssertionError(f"commande inattendue : {cmd}")

    def lancer(self, *args):
        with mock.patch("sys.argv", ["claude_quota.py", *args]):
            return q.main()

    def sonde(self, cinq_h=None, hebdo=None, reset_hebdo=MARDI, reset_5h=None, args=("--reel",)):
        """Un passage en mode réel, avec une réponse simulée du serveur."""
        f = {}
        if cinq_h is not None:
            f["five_hour"] = {"utilization": cinq_h / 100, "resetsAt": reset_5h or VENDREDI_SOIR + 4 * q.HEURE}
        if hebdo is not None:
            f["seven_day"] = {"utilization": hebdo / 100, "resetsAt": reset_hebdo}
        self.reponse = json.dumps({"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": f}})
        return self.lancer(*args)

    def journal(self):
        return q.JOURNAL.read_text(encoding="utf-8")


class Regle(unittest.TestCase):
    def motif(self, pct, ecoule, projection=None):
        return q.decision_hebdo(pct, ecoule, projection, 15, 95)[0]

    def test_exemple_de_dooc(self):
        self.assertIsNone(self.motif(32, 50, 63))

    def test_marge(self):
        self.assertIsNone(self.motif(65, 50))
        self.assertEqual(self.motif(66, 50), "rythme")

    def test_projection(self):
        self.assertIsNone(self.motif(40, 50, 95))
        self.assertEqual(self.motif(40, 50, 96), "rythme")

    def test_plafond(self):
        self.assertIsNone(self.motif(95, 99))
        self.assertEqual(self.motif(96, 99), "plafond")

    def test_debut_de_semaine(self):
        self.assertIsNone(self.motif(1, 0.6))

    def test_part_ecoulee(self):
        self.assertEqual(q.part_ecoulee(MARDI, MARDI - q.SEMAINE), 0)
        self.assertEqual(q.part_ecoulee(MARDI, MARDI - q.SEMAINE / 2), 50)
        self.assertEqual(q.part_ecoulee(MARDI, MARDI + 60), 100)

    def test_reset_de_secours(self):
        self.assertEqual(q.prochain_mardi_7h(VENDREDI_SOIR), MARDI)
        self.assertEqual(q.prochain_mardi_7h(MARDI - 1), MARDI)
        self.assertEqual(q.prochain_mardi_7h(MARDI), MARDI + q.SEMAINE)


class ValeursForcees(Base):
    def test_5h(self):
        self.lancer("--pourcentage", "90")
        self.assertIn("5 h : 90 % >= 85 %", self.journal())
        self.assertEqual(len(self.notifs), 1)

    def test_hebdo_large(self):
        self.lancer("--pourcentage-hebdo", "32")
        self.assertRegex(self.journal(), r"hebdo : 32 % utilisés, 50 % de la semaine écoulés.*on laisse tourner")
        self.assertEqual(self.notifs, [])

    def test_hebdo_trop_vite(self):
        self.lancer("--pourcentage-hebdo", "70")
        self.assertRegex(self.journal(), r"hebdo : 70 %.*limite dépassée, usage > part écoulée \+ 15 points")
        self.assertEqual(self.notifs[0][0], "Quota Claude (test)")

    def test_les_deux(self):
        self.lancer("--pourcentage", "90", "--pourcentage-hebdo", "99")
        self.assertEqual(len(self.notifs), 1)

    def test_refuse_avec_reel(self):
        for option in ("--pourcentage", "--pourcentage-hebdo"):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                self.lancer("--reel", option, "99")

    def test_ne_touche_pas_l_historique(self):
        self.lancer("--pourcentage-hebdo", "70")
        self.assertFalse(q.HISTORIQUE.exists())

    def tearDown(self):
        self.assertEqual(self.taskkill, [])


class Passages(Base):
    def test_tout_va_bien(self):
        self.assertEqual(self.sonde(21, 32), 0)
        self.assertIn("5 h : 21 % < 85 %", self.journal())
        self.assertIn("hebdo : 32 % utilisés, 50 % de la semaine écoulés", self.journal())
        self.assertEqual((self.taskkill, self.notifs), ([], []))

    def test_sonde_muette(self):
        self.reponse = ""
        self.assertEqual(self.lancer("--reel"), 1)
        self.assertEqual((self.taskkill, self.notifs), ([], []))

    def test_5h_coupe_une_fois_et_epargne_jarvis(self):
        self.sonde(90, 32)
        self.sonde(92, 32)
        self.assertEqual(self.taskkill, [{10, 11, 20}])
        self.assertEqual(len(self.notifs), 1)

    def test_5h_marge_avant_reset(self):
        self.sonde(90, 32, reset_5h=VENDREDI_SOIR + 600)
        self.assertEqual(self.taskkill, [])

    def test_5h_etat_deja_enregistre_par_l_ancienne_version(self):
        reset = VENDREDI_SOIR + 4 * q.HEURE
        q.ETAT.write_text(json.dumps({"RÉEL": reset, "coupe": reset}), encoding="utf-8")
        self.sonde(90, 32, reset_5h=reset)
        self.assertEqual((self.taskkill, self.notifs), ([], []))

    def test_hebdo_coupe_une_fois_meme_si_le_reset_bouge(self):
        self.sonde(21, 70)
        self.sonde(21, 71, reset_hebdo=MARDI + 2)
        self.assertEqual(self.taskkill, [{10, 11, 20}])
        self.assertEqual(len(self.notifs), 1)

    def test_plafond_recoupe_une_fois_sans_renotifier(self):
        for pct in (70, 96, 97):
            self.sonde(21, pct)
        self.assertEqual(len(self.taskkill), 2)
        self.assertEqual(len(self.notifs), 1)

    def test_semaine_suivante(self):
        self.sonde(21, 70)
        self.maintenant += q.SEMAINE
        self.sonde(21, 70, reset_hebdo=MARDI + q.SEMAINE)
        self.assertEqual((len(self.taskkill), len(self.notifs)), (2, 2))

    def test_les_deux_limites_une_seule_coupure(self):
        self.sonde(90, 70)
        self.sonde(90, 70)
        self.assertEqual((len(self.taskkill), len(self.notifs)), (1, 1))

    def test_hebdo_sans_5h(self):
        self.sonde(None, 70)
        self.assertEqual(len(self.taskkill), 1)

    def test_5h_sans_hebdo(self):
        self.sonde(21, None)
        self.assertIn("hebdo : inconnu", self.journal())
        self.assertEqual(self.taskkill, [])

    def test_reset_absent(self):
        self.sonde(21, 32, reset_hebdo=None)
        self.assertIn("reset 22/12 à 07 h 00", self.journal())

    def suivre(self, debut, par_jour):
        """28 h de mesures toutes les 2 min, jusqu'à vendredi soir."""
        for minute in range(-28 * 60, 1, 2):
            self.maintenant = VENDREDI_SOIR + minute * 60
            self.sonde(21, debut + par_jour * (minute / 60 + 28) / 24)

    def test_projection_rythme_tranquille(self):
        self.suivre(22, 9)  # 32,5 % vendredi soir, 9 points par jour : ~64 % mardi
        self.assertRegex(self.journal().splitlines()[-1], r"projection 6[345] %.*on laisse tourner")
        self.assertEqual(self.taskkill, [])
        self.assertLess(len(json.loads(q.HISTORIQUE.read_text())), 60)

    def test_projection_trop_rapide(self):
        self.suivre(20, 25)  # 49 % vendredi soir (sous écoulé + 15), mais 25 points par jour
        self.assertIn("projection au reset > 95 %", self.journal())
        self.assertEqual((len(self.taskkill), len(self.notifs)), (1, 1))


if __name__ == "__main__":
    unittest.main()
