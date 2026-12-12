package io.github.avsessisozx.douyinindirici

import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.webkit.JavascriptInterface
import org.json.JSONArray
import org.json.JSONObject

/** Arayüzün (index.html) çağırdığı istekler. Windows sürümündeki server.py'nin karşılığı. */
interface ApiHost {
    fun startDownloadService()
    fun openResult(location: String?)
    fun requestNotificationPermission()
    fun showVerification()
}

class Api(private val host: ApiHost) {

    /** index.html bu nesneyi window.DouyinApp olarak görür. */
    @JavascriptInterface
    fun call(path: String, body: String): String {
        val (status, out) = try {
            handle(path, if (body.isBlank()) null else JSONObject(body))
        } catch (e: Exception) {
            400 to JSONObject().put("error", msg("server.bad_request").toJson())
        }
        return JSONObject().put("status", status).put("body", out).toString()
    }

    private fun err(code: Int, m: Msg) = code to JSONObject().put("error", m.toJson())

    fun handle(fullPath: String, data: JSONObject?): Pair<Int, JSONObject> {
        val path = fullPath.substringBefore('?')
        val query = fullPath.substringAfter('?', "")
        val engine = Core.engine
        return when (path) {
            "/api/ping" -> 200 to JSONObject().put("app", "douyin-indirici").put("version", Core.version())

            "/api/strings" -> {
                val lang = Core.lang()
                val langs = JSONArray()
                for ((code, name) in Core.tr.available()) langs.put(JSONObject().put("code", code).put("name", name))
                200 to JSONObject()
                    .put("lang", lang)
                    .put("setting", Core.settings.lang)
                    .put("languages", langs)
                    .put("platform", "mobile")
                    .put("strings", JSONObject(Core.tr.merged(lang) as Map<*, *>))
            }

            "/api/state" -> {
                val since = Regex("(?:^|&)since=(\\d+)").find(query)?.groupValues?.get(1)?.toIntOrNull() ?: 0
                200 to engine.snapshot(since)
                    .put("settings", Core.settings.toJson())
                    .put("version", Core.version())
                    .put("app_name", Core.text("ui.app_title"))
            }

            "/api/parse" -> 200 to Links.parseForUi(data?.optString("link", "") ?: "")

            "/api/settings" -> {
                Core.saveSettings(Core.settings.merge(data, Core.languages()))
                200 to JSONObject().put("settings", Core.settings.toJson())
            }

            "/api/start" -> {
                val mode = data?.optString("mode", "") ?: ""
                if (mode != Engine.MODE_SINGLE && mode != Engine.MODE_PROFILE && mode != Engine.MODE_HOT) return err(400, msg("server.choose_mode"))
                Core.saveSettings(Core.settings.merge(data?.optJSONObject("settings"), Core.languages()))
                val linkText = data?.optString("link", "") ?: ""
                val arr = data?.optJSONArray("links")
                val many = if (arr != null) List(arr.length()) { arr.optString(it, "") } else Links.split(linkText)
                val update = data?.optBoolean("update", false) ?: false
                // "Yenileri indir" tek profil için de link listesiyle gelir (link kutusu boş): listeyi kullan.
                val e = engine.start(Engine.Job(linkText, mode, Core.settings,
                    links = if (many.size > 1 || (update && many.isNotEmpty())) many.take(500) else emptyList(),
                    update = update))
                if (e != null) return err(400, e)
                host.requestNotificationPermission()
                host.startDownloadService()
                200 to JSONObject().put("ok", true)
            }

            "/api/login" -> {
                val e = engine.start(Engine.Job("", Engine.MODE_LOGIN, Core.settings))
                if (e != null) return err(400, e)
                200 to JSONObject().put("ok", true)
            }

            "/api/stop" -> {
                engine.stop()
                200 to JSONObject().put("ok", true)
            }

            "/api/pause" -> {
                engine.pause()
                200 to JSONObject().put("ok", true)
            }

            "/api/resume" -> {
                engine.resume()
                200 to JSONObject().put("ok", true)
            }

            "/api/retry" -> {
                val e = engine.start(Engine.Job("", Engine.MODE_RETRY, Core.settings))
                if (e != null) return err(400, e)
                host.requestNotificationPermission()
                host.startDownloadService()
                200 to JSONObject().put("ok", true)
            }

            "/api/history-count" -> {
                val n = try { Core.history.count() } catch (e: Exception) { 0 }
                200 to JSONObject().put("count", n)
            }

            "/api/history-list" -> {
                val list = try { Core.history.profiles() } catch (e: Exception) { emptyList() }
                val arr = JSONArray()
                for (p in list) {
                    arr.put(JSONObject().put("sec_uid", p.secUid).put("author", p.author).put("count", p.count)
                        .put("last", p.last).put("scanned", p.scanned).put("folder", "").put("exists", false))
                }
                200 to JSONObject().put("profiles", arr).put("total", list.sumOf { it.count })
            }

            "/api/history-forget" -> {
                if (engine.running) return err(400, msg("engine.already_running"))
                val n = try { Core.history.forget(data?.optString("sec_uid", "") ?: "") } catch (e: Exception) {
                    return err(400, msg("engine.history_failed", "error" to (e.message ?: e.javaClass.simpleName)))
                }
                200 to JSONObject().put("removed", n)
            }

            "/api/history-clear" -> {
                if (engine.running) return err(400, msg("engine.already_running"))
                val n = try { Core.history.clear() } catch (e: Exception) {
                    return err(400, msg("engine.history_failed", "error" to (e.message ?: e.javaClass.simpleName)))
                }
                200 to JSONObject().put("message", msg("server.history_cleared", "n" to n).toJson()).put("count", 0)
            }

            "/api/report" -> {
                val lang = Core.lang()
                val info = listOf(
                    "Sürüm" to Core.version(),
                    "Sistem" to "Android ${android.os.Build.VERSION.RELEASE} (API ${android.os.Build.VERSION.SDK_INT}) · " +
                        "${android.os.Build.MANUFACTURER} ${android.os.Build.MODEL}",
                    "Dil" to lang,
                )
                val text = Report.build(info, Core.settings.toJson(), engine.snapshot(0)) { k, p -> Core.tr.text(k, lang, p) }
                200 to JSONObject().put("text", text).put("lines", text.count { it == '\n' })
            }

            "/api/copy" -> {
                val text = data?.optString("text", "") ?: ""
                val cm = Core.app.getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
                cm.setPrimaryClip(ClipData.newPlainText("rapor", text))
                200 to JSONObject().put("ok", true)
            }

            "/api/clipboard" -> {
                val cm = Core.app.getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
                val text = try { cm.primaryClip?.getItemAt(0)?.coerceToText(Core.app)?.toString() } catch (e: Exception) { null }
                200 to JSONObject().put("text", text ?: "")
            }

            "/api/open-folder" -> {
                host.openResult(engine.lastLocation)
                200 to JSONObject().put("ok", true)
            }

            "/api/show-verify" -> {
                host.showVerification()
                200 to JSONObject().put("ok", true)
            }

            "/api/choose-folder" -> err(400, msg("server.no_folder_dialog"))

            else -> err(404, msg("server.unknown"))
        }
    }
}
