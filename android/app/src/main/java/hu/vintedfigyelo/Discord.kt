package hu.vintedfigyelo

import org.json.JSONArray
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL
import kotlin.concurrent.thread

/** Akciók küldése egy Discord-csatornába webhookkal (fotó, ár, állapot, link). */
object Discord {
    private val queue = java.util.concurrent.LinkedBlockingQueue<JSONObject>()
    @Volatile private var started = false

    fun isWebhook(url: String) = Regex("""^https://(ptb\.|canary\.)?(discord|discordapp)\.com/api/webhooks/\d+/[\w-]+$""").matches(url)

    /** Sorba teszi a küldést; a sor egy szálon, a Discord tempókorlátját betartva megy ki. */
    fun post(url: String, rec: JSONObject) {
        if (!isWebhook(url)) return
        queue.offer(JSONObject().put("url", url).put("rec", rec))
        if (!started) synchronized(this) {
            if (!started) { started = true; thread(isDaemon = true, name = "vf-discord") { loop() } }
        }
    }

    private fun loop() {
        while (true) {
            val job = queue.take()
            var tries = 0
            while (tries++ < 3) {
                val wait = send(job.getString("url"), payload(job.getJSONObject("rec")))
                if (wait <= 0) break
                Thread.sleep(wait)
            }
            Thread.sleep(1200)  // percenként legfeljebb ~50 üzenet, a Discord korlátja alatt
        }
    }

    /** 0 = kész (vagy végleges hiba), >0 = ennyi ms múlva újra (429). */
    private fun send(url: String, body: String): Long = try {
        val c = URL(url).openConnection() as HttpURLConnection
        c.requestMethod = "POST"; c.doOutput = true
        c.connectTimeout = 10000; c.readTimeout = 10000
        c.setRequestProperty("Content-Type", "application/json; charset=utf-8")
        c.setRequestProperty("User-Agent", "VintedFigyelo (github.com/csungusz007-hash/vinted-it-deal-bot)")
        c.outputStream.use { it.write(body.toByteArray(Charsets.UTF_8)) }
        val code = c.responseCode
        if (code == 429) {
            val after = c.getHeaderField("Retry-After")?.toDoubleOrNull() ?: 2.0
            (after * 1000).toLong().coerceIn(500, 60000)
        } else 0L
    } catch (_: Exception) { 0L }

    private fun cut(s: String, n: Int) = if (s.length <= n) s else s.substring(0, n - 1) + "…"

    fun payload(rec: JSONObject): String {
        val (head, body) = Engine.notificationText(rec)
        val title = rec.optString("title_hu").ifEmpty { rec.optString("title") }
        val color = when (rec.optString("rating")) { "great" -> 0x1F9D55; "good" -> 0x2E7D32; "target" -> 0x0B7A75; else -> 0x5C6B73 }
        val fields = JSONArray()
            .put(JSONObject().put("name", "Ár").put("value", rec.optString("price_label").ifEmpty { "?" }).put("inline", true))
            .put(JSONObject().put("name", "Díjjal").put("value", "${rec.optLong("total_huf")} Ft").put("inline", true))
            .put(JSONObject().put("name", "Állapot").put("value", rec.optString("status").ifEmpty { "nincs megadva" }).put("inline", true))
        rec.opt("median_huf").let { if (it is Number) fields.put(JSONObject().put("name", "Piaci ár").put("value", "kb. ${it.toLong()} Ft").put("inline", true)) }
        fields.put(JSONObject().put("name", "Ország").put("value", rec.optString("country").uppercase()).put("inline", true))
        val embed = JSONObject()
            .put("title", cut(head, 250))
            .put("url", rec.optString("url"))
            .put("description", cut(title + "\n" + body.substringAfter("\n", ""), 1000))
            .put("color", color)
            .put("fields", fields)
            .put("footer", JSONObject().put("text", cut(rec.optString("search"), 200)))
        rec.optString("photo").takeIf { it.startsWith("https://") }?.let { embed.put("thumbnail", JSONObject().put("url", it)) }
        return JSONObject().put("username", "Vinted IT-figyelő").put("embeds", JSONArray().put(embed)).toString()
    }
}
