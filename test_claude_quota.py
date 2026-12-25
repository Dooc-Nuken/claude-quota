"""Tests sans sonde, sans notification et sans coupure : tout effet de bord est remplacé. `python -m unittest`"""
import contextlib
import io
import json
import os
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
    12: (10, r"C:\Users\moi\AppData\Roaming\Claude\claude-code\2.1\claude.exe", "claude --resume"),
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
        self.remplacer(q, "COUPEES", d / "sessions_coupees.json")
        self.remplacer(q, "QUOTA", d / "dernier_quota.json")
        self.remplacer(q, "REGISTRE", d / "registre")
        self.remplacer(q, "TRANSCRIPTS", d / "projects")
        self.procs = dict(PROCS)
        self.lances = []
        self.remplacer(q.subprocess, "Popen", lambda cmd, **k: self.lances.append((cmd, k["cwd"])))
        self.remplacer(q, "processus", lambda: self.procs)
        self.remplacer(q, "notifier", lambda titre, texte, **_: self.notifs.append((titre, texte)) or True)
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

    def test_rythme_normal(self):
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
        self.assertEqual(self.taskkill, [{10, 11, 12, 20}])
        self.assertEqual(len(self.notifs), 1)

    def test_5h_en_pause(self):
        def pause(jusqua):
            (q.DONNEES / "pause_5h.json").write_text(json.dumps({"jusqua": jusqua}))
        pause(VENDREDI_SOIR + q.HEURE)
        self.sonde(99, 32)
        self.assertEqual((self.taskkill, self.notifs), ([], []))
        self.sonde(99, 96)  # la semaine, elle, coupe toujours
        self.assertEqual(len(self.taskkill), 1)

    def test_5h_pause_perimee_trop_longue_ou_illisible(self):
        for contenu in ({"jusqua": VENDREDI_SOIR - 1}, {"jusqua": VENDREDI_SOIR + 13 * q.HEURE}, {"jusqua": "x"}, []):
            with self.subTest(contenu):
                (q.DONNEES / "pause_5h.json").write_text(json.dumps(contenu))
                self.assertIsNone(q.pause_5h(VENDREDI_SOIR))
        self.sonde(99, 32)
        self.assertEqual(len(self.taskkill), 1)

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
        self.assertEqual(self.taskkill, [{10, 11, 12, 20}])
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


class SessionsCoupees(Base):
    RESET_5H = VENDREDI_SOIR + 4 * q.HEURE

    def setUp(self):
        super().setUp()
        self.dossier = q.DONNEES / "mon-projet"
        for d in (q.REGISTRE, q.TRANSCRIPTS / "p", self.dossier):
            d.mkdir(parents=True)
        self.fiche(20, "id-cli", "Ma CLI", "cli", "busy")
        self.fiche(12, "id-desktop", "Mon Desktop", "claude-desktop", "idle")
        self.fiche(31, "id-jarvis", "Jarvis", "sdk-cli", "idle")
        self.transcript("id-cli", [
            ("user", "<pasted_content id=\"1\">Range le dépôt</pasted_content>"),
            ("assistant", [{"type": "text", "text": "Je lance les tests."},
                           {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"description": "Run tests"}}]),
        ])
        self.transcript("id-desktop", [
            ("user", "Quelle heure est-il ?"),
            ("assistant", [{"type": "tool_use", "id": "t2", "name": "Bash", "input": {}}]),
            ("user", [{"type": "tool_result", "tool_use_id": "t2", "content": "20 h"}]),
            ("assistant", [{"type": "text", "text": "Il est 20 h."}]),
            ("user", "<system-reminder>rien</system-reminder>"),
        ])

    def fiche(self, pid, ident, nom, entree, statut):
        (q.REGISTRE / f"{pid}.json").write_text(json.dumps({
            "pid": pid, "sessionId": ident, "name": nom, "cwd": str(self.dossier), "entrypoint": entree,
            "status": statut}), encoding="utf-8")

    def transcript(self, ident, messages):
        f = q.TRANSCRIPTS / "p" / f"{ident}.jsonl"
        f.write_text("\n".join(json.dumps({"type": role, "message": {"role": role, "content": c}})
                               for role, c in messages), encoding="utf-8")
        os.utime(f, (VENDREDI_SOIR, VENDREDI_SOIR))

    def coupees(self):
        return json.loads(q.COUPEES.read_text(encoding="utf-8"))

    def commande(self, *args):
        sortie = io.StringIO()
        with contextlib.redirect_stdout(sortie):
            code = self.lancer(*args)
        return code, sortie.getvalue()

    def apres_reset(self, minutes, cinq_h=2, hebdo=33):
        self.maintenant = self.RESET_5H + minutes * 60
        self.sonde(cinq_h, hebdo, reset_5h=self.RESET_5H + 5 * q.HEURE)

    def test_retient_nom_dossier_type_et_etat_sans_jarvis(self):
        self.sonde(90, 32)
        s = {x["id"]: x for x in self.coupees()["sessions"]}
        self.assertEqual(set(s), {"id-cli", "id-desktop"})
        cli, desktop = s["id-cli"], s["id-desktop"]
        self.assertEqual((cli["nom"], cli["type"], cli["occupee"]), ("Ma CLI", "CLI", True))
        self.assertEqual((cli["derniere_demande"], cli["outil_en_cours"]), ("Range le dépôt", "Bash Run tests"))
        self.assertEqual((desktop["type"], desktop["occupee"], desktop["outil_en_cours"]), ("Desktop", False, ""))
        self.assertEqual((desktop["derniere_demande"], desktop["dernier_message"]),
                         ("Quelle heure est-il ?", "Il est 20 h."))

    def test_session_jamais_utilisee_ignoree(self):
        (q.TRANSCRIPTS / "p" / "id-cli.jsonl").unlink()
        self.sonde(90, 32)
        self.assertEqual([x["id"] for x in self.coupees()["sessions"]], ["id-desktop"])

    def test_mode_test_ne_retient_rien(self):
        self.sonde(90, 32, args=())
        self.assertFalse(q.COUPEES.exists())

    def test_une_erreur_n_empeche_pas_la_coupure(self):
        with mock.patch.object(q, "ou_elle_en_etait", side_effect=KeyError("x")):
            self.sonde(90, 32)
        self.assertEqual(len(self.taskkill), 1)

    def test_annonce_ntfy_une_seule_fois_si_jarvis_ne_lit_pas(self):
        self.sonde(90, 32)
        for minute in (2, 4, 8, 10):
            self.apres_reset(minute)
        self.assertEqual(len(self.notifs), 2)  # la coupure, puis le retour
        self.assertIn("2 sessions Claude avaient été coupées", self.notifs[1][1])
        self.assertTrue(self.notifs[1][0].isascii())

    def test_annonce_lue_par_jarvis_pas_de_ntfy(self):
        self.sonde(90, 32)
        self.assertEqual(self.commande("annonce"), (0, ""))  # trop tôt
        self.apres_reset(2)
        self.assertIn("Ma CLI (CLI, dossier mon-projet) : en plein travail (Bash Run tests)",
                      self.commande("annonce")[1])
        self.assertEqual(self.commande("annonce"), (0, ""))
        self.apres_reset(20)
        self.assertEqual(len(self.notifs), 1)

    def test_pas_d_annonce_sans_quota_redescendu(self):
        self.sonde(90, 32)
        self.sonde(10, 32)  # avant le reset
        self.apres_reset(2, cinq_h=50)
        self.apres_reset(4, hebdo=80)
        self.apres_reset(6, hebdo=None)
        self.reponse = ""
        self.lancer("--reel")
        self.assertIsNone(self.coupees()["annonce_prete_le"])

    def test_deux_coupures_avant_l_annonce_gardent_toutes_les_sessions(self):
        self.sonde(90, 32)
        del self.procs[20]
        self.sonde(90, 70)
        self.assertEqual({x["id"] for x in self.coupees()["sessions"]}, {"id-cli", "id-desktop"})

    def test_rien_n_est_relance_tout_seul(self):
        self.sonde(90, 32)
        for minute in (2, 10, 60):
            self.apres_reset(minute)
        self.assertEqual(self.lances, [])

    def test_relancer_une_seule_fois(self):
        self.sonde(90, 32)
        self.assertEqual(self.commande("relancer", "id-cli")[0], 1)  # encore ouverte
        self.procs = {}
        self.assertEqual(self.commande("relancer", "id-cli")[0], 0)
        self.assertEqual(self.commande("relancer", "id-cli")[0], 1)
        self.assertEqual(self.lances, [([str(q.CLAUDE), "--resume", "id-cli"], str(self.dossier))])
        self.assertEqual(self.commande("relancer", "9")[0], 1)

    def test_une_session_rouverte_a_la_main_quitte_la_liste(self):
        self.sonde(90, 32)
        self.maintenant += 1800
        os.utime(q.TRANSCRIPTS / "p" / "id-cli.jsonl", (self.maintenant, self.maintenant))
        del self.procs[20]
        self.sonde(90, 70)
        self.assertEqual({x["id"] for x in self.coupees()["sessions"]}, {"id-desktop"})

    def test_quota_note_pour_la_relance(self):
        for cinq_h, hebdo, possible in ((60, 32, True), (71, 32, False), (60, 63, False)):
            self.sonde(cinq_h, hebdo, args=("--reel", "--seuil", "75"))
            self.assertEqual(json.loads(q.QUOTA.read_text(encoding="utf-8"))["relance_possible"], possible)

    def test_liste_lisible(self):
        self.assertIn("Aucune session", self.commande("sessions")[1])
        self.sonde(90, 32)
        sortie = self.commande("sessions")[1]
        self.assertIn("id id-cli", sortie)
        self.assertIn("dernier message de Claude : Il est 20 h.", sortie)


class CoupureLevee(Base):
    """Nuit (--nuit) et mode libre (commande libre)."""
    MINUIT = datetime(2026, 12, 19, 0, 30).timestamp()

    def passage(self, cinq_h, hebdo, heure=None, nuit="23h-9h"):
        self.maintenant = heure or self.maintenant
        self.sonde(cinq_h, hebdo, reset_5h=self.maintenant + 4 * q.HEURE,
                   args=("--reel", "--seuil", "75", "--nuit", nuit))

    def libre(self, *args):
        sortie = io.StringIO()
        with contextlib.redirect_stdout(sortie):
            code = self.lancer("libre", *args)
        return code, sortie.getvalue()

    def possible(self):
        return json.loads(q.QUOTA.read_text(encoding="utf-8"))["relance_possible"]

    def test_plage(self):
        def fin(plage, *heure):
            t = q.fin_de_nuit(q.lire_plage(plage), datetime(2026, 12, 18, *heure).timestamp())
            return t and datetime.fromtimestamp(t).strftime("%d %Hh%M")
        self.assertEqual(fin("23h-9h", 22, 59), None)
        self.assertEqual(fin("23h-9h", 23, 0), "19 09h00")
        self.assertEqual(fin("23h-9h", 2, 34), "18 09h00")
        self.assertEqual(fin("23h-9h", 8, 59), "18 09h00")
        self.assertEqual(fin("23h-9h", 9, 0), None)
        self.assertEqual(fin("0h30-7h15", 0, 29), None)
        self.assertEqual(fin("0h30-7h15", 7, 14), "18 07h15")
        self.assertEqual(fin("0h30-7h15", 7, 15), None)
        self.assertIsNone(q.fin_de_nuit(None, self.MINUIT))

    def test_plage_illisible_refusee(self):
        for plage in ("23h", "25h-9h", "23h60-9h", "9h-9h", "9h-8h59", "nuit", ""):
            with self.subTest(plage), self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                self.lancer("--reel", "--nuit", plage)

    def test_la_nuit_ne_coupe_pas_sur_5h(self):
        self.passage(99, 32, self.MINUIT)
        self.assertEqual((self.taskkill, self.notifs), ([], []))
        self.assertIn("en pause jusqu'au 19/12 à 09 h 00 (nuit)", self.journal())

    def test_la_nuit_coupe_encore_sur_la_semaine(self):
        self.passage(99, 96, self.MINUIT)
        self.assertEqual(len(self.taskkill), 1)

    def test_le_jour_coupe_sur_5h(self):
        self.passage(76, 32)
        self.assertEqual(len(self.taskkill), 1)

    def test_sans_option_la_nuit_coupe(self):
        self.maintenant = self.MINUIT
        self.sonde(99, 32, reset_5h=self.MINUIT + 4 * q.HEURE)
        self.assertEqual(len(self.taskkill), 1)

    def test_libre_leve_les_deux_coupures_puis_expire(self):
        code, sortie = self.libre("--jusqua", "21h")
        self.assertEqual(code, 0)
        self.assertIn("18/12 à 21 h 00", sortie)
        self.passage(99, 99)
        self.assertEqual((self.taskkill, self.notifs), ([], []))
        self.assertRegex(self.journal(), r"hebdo : 99 %.*usage > 95 %, mais mode libre jusqu'au 18/12 à 21 h 00")
        self.passage(99, 99, datetime(2026, 12, 18, 21, 0).timestamp())
        self.assertEqual(len(self.taskkill), 1)

    def test_libre_par_defaut_jusqu_au_reset_mesure(self):
        mercredi = MARDI + q.JOUR
        self.sonde(21, 32, reset_hebdo=mercredi)
        self.libre()
        self.assertEqual(q.fin_libre(self.maintenant), mercredi)

    def test_libre_sans_mesure_valable_demande_une_heure(self):
        self.assertEqual(self.libre()[0], 1)
        self.sonde(21, 32)
        self.maintenant = MARDI + 60  # la dernière mesure date de la semaine d'avant
        self.assertEqual(self.libre()[0], 1)
        self.assertIsNone(q.fin_libre(self.maintenant))

    def test_libre_s_arrete_si_la_semaine_est_remise_a_zero_en_avance(self):
        self.sonde(21, 90)
        taskkill = len(self.taskkill)
        self.libre()
        self.sonde(21, 99, reset_hebdo=MARDI + 2)  # même semaine : l'heure donnée par le serveur bouge un peu
        self.assertEqual(len(self.taskkill), taskkill)
        self.sonde(21, 70, reset_hebdo=VENDREDI_SOIR + q.SEMAINE)
        self.assertEqual(len(self.taskkill), taskkill + 1)
        self.assertIsNone(q.fin_libre(self.maintenant))

    def test_libre_jusqu_a_une_heure_survit_a_la_remise_a_zero(self):
        self.sonde(21, 32)
        self.libre("--jusqua", "21h")
        self.sonde(21, 70, reset_hebdo=VENDREDI_SOIR + q.SEMAINE)
        self.assertEqual(self.taskkill, [])

    def test_libre_stop(self):
        self.sonde(21, 32)
        self.assertEqual(self.libre()[0], 0)
        self.libre("stop")
        self.libre("stop")  # déjà arrêté : pas d'erreur
        self.passage(21, 96)
        self.assertEqual(len(self.taskkill), 1)

    def test_libre_refuse_ce_qu_il_ne_comprend_pas(self):
        self.assertEqual(self.libre("--jusqua", "demain")[0], 1)
        for args in (("oui",), ("stop", "--jusqua", "9h")):
            with self.subTest(args), self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                self.lancer("libre", *args)
        self.assertIsNone(q.fin_libre(self.maintenant))

    def test_libre_trop_long_ignore(self):
        (q.DONNEES / "libre.json").write_text(json.dumps({"jusqua": VENDREDI_SOIR + q.SEMAINE + 60}))
        self.passage(99, 32)
        self.assertEqual(len(self.taskkill), 1)

    def test_relance_groupee_suit_la_coupure(self):
        self.passage(90, 32)
        self.assertFalse(self.possible())
        self.passage(90, 32, self.MINUIT)
        self.assertTrue(self.possible())
        self.passage(97, 32, self.MINUIT)
        self.assertFalse(self.possible())
        self.passage(21, 93, self.MINUIT)
        self.assertFalse(self.possible())
        self.libre()
        self.passage(21, 93)
        self.assertTrue(self.possible())
        self.passage(21, 97)
        self.assertFalse(self.possible())


class Ntfy(unittest.TestCase):
    """Aucun envoi réel : urlopen est remplacé."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        d = Path(tmp.name)
        self.requetes, self.en_panne = [], ()
        for objet, nom, valeur in ((q, "DONNEES", d), (q, "JOURNAL", d / "journal.log"), (q, "NTFY_URLS", d / "urls"),
                                   (q, "NTFY_JETON", d / "token"), (q.urllib.request, "urlopen", self.faux_envoi)):
            p = mock.patch.object(objet, nom, valeur)
            p.start()
            self.addCleanup(p.stop)

    def faux_envoi(self, req, **_):
        self.requetes.append(req)
        if req.full_url in self.en_panne:
            raise OSError("panne")

    def test_sans_configuration_rien_n_est_envoye(self):
        self.assertFalse(q.notifier("Titre", "texte"))
        self.assertEqual(self.requetes, [])

    def test_adresse_de_secours_et_jeton(self):
        q.NTFY_URLS.write_text("http://a.test/x\n\nhttp://b.test/x\n", encoding="utf-8")
        q.NTFY_JETON.write_text("jeton-de-test\n")
        self.en_panne = ("http://a.test/x",)
        self.assertTrue(q.notifier("Titre", "texte"))
        self.assertEqual([r.full_url for r in self.requetes], ["http://a.test/x", "http://b.test/x"])
        self.assertEqual(self.requetes[1].get_header("Authorization"), "Bearer jeton-de-test")
        self.assertEqual(self.requetes[1].get_header("X-escalade"), "voix")

    def test_jeton_facultatif(self):
        q.NTFY_URLS.write_text("http://a.test/x", encoding="utf-8")
        self.assertTrue(q.notifier("Titre", "texte", escalade=False))
        self.assertFalse(self.requetes[0].has_header("Authorization"))
        self.assertFalse(self.requetes[0].has_header("X-escalade"))


if __name__ == "__main__":
    unittest.main()
