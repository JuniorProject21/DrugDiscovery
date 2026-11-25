package com.inhibitai.app.ui

import com.inhibitai.app.compound
import com.inhibitai.app.data.PredictionStatus
import com.inhibitai.app.ui.screens.HistoryFilter
import com.inhibitai.app.ui.screens.SortOrder
import com.inhibitai.app.ui.screens.historyResults
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import java.time.LocalDateTime
import kotlin.system.measureTimeMillis

/**
 * What the History screen shows for a given filter, search and sort. This is the logic behind
 * the most-used screen in the app and it was previously only ever checked by eye.
 */
class HistoryResultsTest {

    private val day = LocalDateTime.of(2026, 11, 20, 12, 0)

    private val all = listOf(
        compound("1", "Olaparib", PredictionStatus.ACTIVE, isSaved = true, at = day),
        compound("2", "Aspirin", PredictionStatus.INACTIVE, at = day.minusDays(1)),
        compound("3", "16F", PredictionStatus.UNCERTAIN, at = day.minusDays(2)),
        compound("4", "Veliparib", PredictionStatus.ACTIVE, at = day.minusDays(3)),
    )

    private fun results(
        filter: HistoryFilter = HistoryFilter.ALL,
        query: String = "",
        sort: SortOrder = SortOrder.NEWEST,
    ) = historyResults(all, filter, query, sort).map { it.id }

    @Test
    fun `everything is shown by default, newest first`() {
        assertEquals(listOf("1", "2", "3", "4"), results())
    }

    @Test
    fun `each filter keeps only its own verdict`() {
        assertEquals(listOf("1", "4"), results(filter = HistoryFilter.ACTIVE))
        assertEquals(listOf("2"), results(filter = HistoryFilter.INACTIVE))
        assertEquals(listOf("3"), results(filter = HistoryFilter.UNCERTAIN))
    }

    @Test
    fun `the saved filter is about the bookmark, not the verdict`() {
        assertEquals(listOf("1"), results(filter = HistoryFilter.SAVED))
    }

    @Test
    fun `search ignores case and matches part of a name`() {
        assertEquals(listOf("1"), results(query = "olap"))
        assertEquals(listOf("1"), results(query = "OLAPARIB"))
    }

    @Test
    fun `search also looks at the structure, not just the name`() {
        val labelled = listOf(compound("9", "XYZ-001").copy(smiles = "CC(=O)Oc1ccccc1C(=O)O"))
        assertEquals(1, historyResults(labelled, HistoryFilter.ALL, "c1ccccc1", SortOrder.NEWEST).size)
    }

    @Test
    fun `search finds a compound by the name PubChem gave it`() {
        val renamed = listOf(compound("9", "16F").copy(commonName = "Rucaparib"))
        assertEquals(1, historyResults(renamed, HistoryFilter.ALL, "rucap", SortOrder.NEWEST).size)
    }

    @Test
    fun `a search that matches nothing returns nothing rather than everything`() {
        assertTrue(results(query = "zzzz").isEmpty())
    }

    @Test
    fun `whitespace in the box is not treated as a search`() {
        assertEquals(4, results(query = "   ").size)
    }

    @Test
    fun `the filter is applied before the search`() {
        assertEquals("searching inside Active should not bring back an inactive compound",
            emptyList<String>(), results(filter = HistoryFilter.ACTIVE, query = "aspirin"))
    }

    @Test
    fun `sorting puts them in the asked-for order`() {
        assertEquals(listOf("4", "3", "2", "1"), results(sort = SortOrder.OLDEST))
        assertEquals(listOf("1", "2", "3", "4"), results(sort = SortOrder.NEWEST))
    }

    @Test
    fun `sorting by confidence puts the most confident first`() {
        val mixed = listOf(
            compound("low").copy(confidence = 40),
            compound("high").copy(confidence = 99),
            compound("mid").copy(confidence = 70),
        )
        assertEquals(listOf("high", "mid", "low"),
            historyResults(mixed, HistoryFilter.ALL, "", SortOrder.CONFIDENCE).map { it.id })
    }

    @Test
    fun `a long history is filtered quickly enough to type into`() {
        val many = (1..5_000).map { compound("$it", if (it % 2 == 0) "Olaparib $it" else "XYZ-$it") }
        val ms = measureTimeMillis {
            repeat(10) { historyResults(many, HistoryFilter.ALL, "olap", SortOrder.NEWEST) }
        }
        assertTrue("5,000 rows searched ten times took ${ms}ms", ms < 1_000)
    }
}
