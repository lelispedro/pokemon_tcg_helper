"""Testes unitários para o otimizador de compras e ranking de edições."""

from __future__ import annotations

import csv
import tempfile
import unittest
from pathlib import Path

from pokemon_tcg.precos.otimizador import (
    CartaId,
    Oferta,
    OptimizationConfig,
    _otimizar_heuristica,
    executar_pipeline,
    filtrar_por_edicoes,
    resolver_cenario,
    resolver_edicoes_prioritarias,
)
from pokemon_tcg.precos.ranking_edicoes import calcular_ranking_edicoes


def _oferta(edicao: str, numero: str, loja: str, preco: float, variante: str = "Normal") -> Oferta:
    carta = CartaId(edicao=edicao, numero=numero, variante=variante)
    return Oferta(
        carta=carta,
        nome=f"Carta {numero}",
        preco_usd=1.0,
        rank=1,
        loja=loja,
        preco_brl=preco,
        idioma="Português",
        estado="NM",
        url=f"https://example.com/{numero}",
    )


class TestOtimizador(unittest.TestCase):
    def test_compatibilidade_padrao_concentra_em_menos_lojas(self) -> None:
        c1 = CartaId("Stellar Crown (SCR)", "001", "Normal")
        c2 = CartaId("Stellar Crown (SCR)", "002", "Normal")
        ofertas = {
            c1: [_oferta("Stellar Crown (SCR)", "001", "Loja A", 5.0), _oferta("Stellar Crown (SCR)", "001", "Loja B", 4.5)],
            c2: [_oferta("Stellar Crown (SCR)", "002", "Loja A", 5.0), _oferta("Stellar Crown (SCR)", "002", "Loja C", 4.5)],
        }
        res = resolver_cenario(ofertas, max_lojas=3)
        self.assertEqual(res.qtd_cartas, 2)
        self.assertEqual(res.qtd_lojas, 1)
        self.assertEqual(res.lojas_selecionadas, ["Loja A"])
        self.assertAlmostEqual(res.custo_cartas, 10.0)

    def test_budget_target_respeitado_milp_e_heuristica(self) -> None:
        c1 = CartaId("Stellar Crown (SCR)", "001", "Normal")
        c2 = CartaId("Stellar Crown (SCR)", "002", "Normal")
        c3 = CartaId("Stellar Crown (SCR)", "003", "Normal")
        ofertas = {
            c1: [_oferta("Stellar Crown (SCR)", "001", "Loja A", 4.0)],
            c2: [_oferta("Stellar Crown (SCR)", "002", "Loja A", 6.0)],
            c3: [_oferta("Stellar Crown (SCR)", "003", "Loja A", 12.0)],
        }
        res_milp = resolver_cenario(ofertas, max_lojas=2, budget_target=10.0)
        self.assertLessEqual(res_milp.custo_cartas, 10.0 + 1e-9)
        self.assertEqual(res_milp.qtd_cartas, 2)

        cartas = sorted(ofertas.keys(), key=lambda c: (c.edicao, c.numero, c.variante))
        res_heur = _otimizar_heuristica(cartas, ["Loja A"], ofertas, max_lojas=2, budget_target=10.0)
        self.assertLessEqual(res_heur.custo_cartas, 10.0 + 1e-9)
        self.assertEqual(res_heur.qtd_cartas, 2)

    def test_priority_sets_strict_e_nao_strict_sem_abrir_loja_extra(self) -> None:
        scr1 = CartaId("Stellar Crown (SCR)", "001", "Normal")
        jtg1 = CartaId("Journey Together (JTG)", "001", "Normal")
        jtg2 = CartaId("Journey Together (JTG)", "002", "Normal")

        # Loja A tem SCR1 (R$ 10) e JTG1 (R$ 5); Loja B tem apenas JTG2 (R$ 3)
        ofertas = {
            scr1: [_oferta("Stellar Crown (SCR)", "001", "Loja A", 10.0)],
            jtg1: [_oferta("Journey Together (JTG)", "001", "Loja A", 5.0)],
            jtg2: [_oferta("Journey Together (JTG)", "002", "Loja B", 3.0)],
        }

        # Modo estrito: apenas SCR
        resolvidas = resolver_edicoes_prioritarias(["Stellar Crown (SCR)", "Journey Together (JTG)"], ["SCR"])
        self.assertEqual(resolvidas, ["Stellar Crown (SCR)"])
        estritas = filtrar_por_edicoes(ofertas, resolvidas)
        res_estrito = resolver_cenario(estritas, max_lojas=3, budget_target=20.0)
        self.assertEqual(set(res_estrito.atribuicoes.keys()), {scr1})

        # Modo prioridade (strict=False): prioriza SCR, aproveita orçamento com JTG1 na Loja A,
        # mas NÃO abre a Loja B só para pegar JTG2
        res_prio = resolver_cenario(
            ofertas,
            max_lojas=3,
            budget_target=20.0,
            priority_rank_por_edicao={"Stellar Crown (SCR)": 0},
        )
        self.assertEqual(res_prio.lojas_selecionadas, ["Loja A"])
        self.assertEqual(set(res_prio.atribuicoes.keys()), {scr1, jtg1})
        self.assertAlmostEqual(res_prio.custo_cartas, 15.0)

    def test_ranking_edicoes_e_pipeline_completo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ed_dir = tmp_path / "edicoes"
            out_dir = tmp_path / "compras"
            analytics_dir = tmp_path / "analytics"
            ed_dir.mkdir(parents=True)
            analytics_dir.mkdir(parents=True)

            # SCR custa R$ 6.00 (2 cartas), JTG custa R$ 18.00 (1 carta)
            with (ed_dir / "liga_scr.csv").open("w", encoding="utf-8", newline="") as f:
                w = csv.writer(f)
                w.writerow(["Edicao", "Numero_Carta", "Nome_Carta", "Variante_Necessaria", "Rank_Oferta", "Loja", "Preco_BRL", "Idioma", "Estado"])
                w.writerow(["Stellar Crown (SCR)", "001", "Bulbasaur", "Normal", 1, "Loja A", "2.00", "Português", "NM"])
                w.writerow(["Stellar Crown (SCR)", "002", "Ivysaur", "Normal", 1, "Loja A", "4.00", "Português", "NM"])

            with (ed_dir / "liga_jtg.csv").open("w", encoding="utf-8", newline="") as f:
                w = csv.writer(f)
                w.writerow(["Edicao", "Numero_Carta", "Nome_Carta", "Variante_Necessaria", "Rank_Oferta", "Loja", "Preco_BRL", "Idioma", "Estado"])
                w.writerow(["Journey Together (JTG)", "010", "Pikachu", "Normal", 1, "Loja B", "18.00", "Português", "NM"])

            ranking = calcular_ranking_edicoes(pasta_edicoes=ed_dir, analytics_dir=analytics_dir)
            self.assertEqual([r.set_code for r in ranking], ["SCR", "JTG"])
            self.assertAlmostEqual(ranking[0].custo_medio_completar, 6.0)
            self.assertAlmostEqual(ranking[1].custo_medio_completar, 18.0)

            cfg = OptimizationConfig(
                pasta_entrada=ed_dir,
                pasta_saida=out_dir,
                max_card_price=15.0,  # remove JTG (18.00) pelo teto
                budget_target=10.0,
                use_ranking_edicoes=True,
                max_lojas=2,
                cenarios_lojas=(1, 2),
                analytics_dir=analytics_dir,
            )
            resultados = executar_pipeline(config=cfg)
            self.assertTrue(resultados)
            self.assertTrue((out_dir / "ranking_edicoes.csv").exists())
            melhor = next(r for r in resultados if r.max_lojas == 2)
            self.assertEqual(melhor.qtd_cartas, 2)
            self.assertAlmostEqual(melhor.custo_cartas, 6.0)


if __name__ == "__main__":
    unittest.main()
