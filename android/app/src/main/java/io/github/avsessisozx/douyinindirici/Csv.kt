package io.github.avsessisozx.douyinindirici

/** bilgi.csv için ";" ile ayrılmış satırlar (Windows'taki csv modülüyle aynı biçim; Excel Türkçe ayarında düzgün açılır). */
object Csv {
    fun line(fields: List<String>): String = fields.joinToString(";") { f ->
        if (f.any { it == ';' || it == '"' || it == '\n' || it == '\r' }) "\"" + f.replace("\"", "\"\"") + "\"" else f
    } + "\r\n"

    fun parse(text: String): List<List<String>> {
        val rows = ArrayList<List<String>>()
        var row = ArrayList<String>()
        val cur = StringBuilder()
        var quoted = false
        var i = 0
        while (i < text.length) {
            val c = text[i]
            if (quoted) {
                if (c == '"') {
                    if (i + 1 < text.length && text[i + 1] == '"') { cur.append('"'); i++ } else quoted = false
                } else cur.append(c)
            } else when (c) {
                '"' -> quoted = true
                ';' -> { row.add(cur.toString()); cur.setLength(0) }
                '\r' -> {}
                '\n' -> { row.add(cur.toString()); cur.setLength(0); rows.add(row); row = ArrayList() }
                else -> cur.append(c)
            }
            i++
        }
        if (cur.isNotEmpty() || row.isNotEmpty()) { row.add(cur.toString()); rows.add(row) }
        return rows
    }
}
