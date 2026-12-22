from residencial_aurora.regulation import Regulation


def test_article_markers_and_chapter_boundaries_are_parsed():
    regulation = Regulation()

    article_20 = regulation.search("sinos de vento alarmes sonoros sacadas ruído contínuo")
    assert [item["artigo"] for item in article_20["trechos"]] == ["Art. 20"]
    assert "avaliação prévia da administração" in article_20["trechos"][0]["texto"]
    assert "Capítulo IV" not in article_20["trechos"][0]["texto"]

    pool_hours = regulation.search("piscina de segunda a sábado horários")
    assert pool_hours["trechos"]
    assert pool_hours["trechos"][0]["artigo"] == "Art. 22"
    assert "22h" in pool_hours["trechos"][0]["texto"]

    sunday_pool_hours = regulation.search("Qual é o horário da piscina no domingo?")
    assert sunday_pool_hours["trechos"]
    assert sunday_pool_hours["trechos"][0]["artigo"] == "Art. 22"
    assert "9h" in sunday_pool_hours["trechos"][0]["texto"]
    assert "20h" in sunday_pool_hours["trechos"][0]["texto"]
