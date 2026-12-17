from cal_iut.api import mailer, relecture


def test_mail_dit_que_les_creneaux_ne_sont_pas_definitifs():
    _, texte, html = relecture.texte_du_mail("Dupont", "S2", "https://x/#l", 12, 14)
    assert "ordre des modules" in texte.lower() and "pas définitifs" in html


def test_reply_to_vient_de_l_environnement(monkeypatch):
    monkeypatch.delenv("RESEND_REPLY_TO", raising=False)
    assert mailer.reply_to_relecture() is None
    monkeypatch.setenv("RESEND_REPLY_TO", " a@b.fr ")
    assert mailer.reply_to_relecture() == "a@b.fr"
