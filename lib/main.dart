import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:dio/dio.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:gal/gal.dart';
import 'package:http/http.dart' as http;
import 'package:path_provider/path_provider.dart';

/// عنوان السيرفر. من غير / في الآخر ومن غير /extract.
const String kBaseUrl = "https://YOUR-SERVER-URL.onrender.com";

void main() {
  WidgetsFlutterBinding.ensureInitialized();
  SystemChrome.setSystemUIOverlayStyle(
    const SystemUiOverlayStyle(
      statusBarColor: Colors.transparent,
      statusBarIconBrightness: Brightness.light,
    ),
  );
  runApp(const RouboApp());
}

class RouboApp extends StatelessWidget {
  const RouboApp({super.key});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'ROUBO',
      debugShowCheckedModeBanner: false,
      theme: ThemeData(
        fontFamily: 'Cairo',
        brightness: Brightness.dark,
        scaffoldBackgroundColor: const Color(0xFF0A0C10),
        colorScheme: const ColorScheme.dark(
          primary: Color(0xFF7B61FF),
          secondary: Color(0xFF00E5FF),
          surface: Color(0xFF141720),
        ),
      ),
      home: const RouboHomeScreen(),
    );
  }
}

class RouboHomeScreen extends StatefulWidget {
  const RouboHomeScreen({super.key});

  @override
  State<RouboHomeScreen> createState() => _RouboHomeScreenState();
}

class _RouboHomeScreenState extends State<RouboHomeScreen> {
  final TextEditingController _urlController = TextEditingController();

  String _analyzedUrl = "";
  String _selectedQuality = "1080";
  bool _isAnalyzing = false;
  bool _isDownloading = false;
  double _downloadProgress = 0.0;
  Map<String, dynamic>? _videoInfo;
  final List<Map<String, String>> _downloadHistory = [];

  @override
  void initState() {
    super.initState();
    // صحي السيرفر بدري، عشان لو كان نايم (خطة مجانية) يصحى قبل ما تبعت اللينك.
    unawaited(_wakeServer());
  }

  Future<void> _wakeServer() async {
    try {
      await http.get(Uri.parse("$kBaseUrl/")).timeout(const Duration(seconds: 90));
    } catch (_) {
      // مفيش مشكلة، التحليل نفسه هيبلّغ لو السيرفر مش شغال.
    }
  }

  @override
  void dispose() {
    _urlController.dispose();
    super.dispose();
  }

  Future<void> _pasteClipboard() async {
    final data = await Clipboard.getData(Clipboard.kTextPlain);
    if (!mounted) return;
    final text = data?.text?.trim() ?? "";
    if (text.isNotEmpty) {
      setState(() {
        _urlController.text = text;
      });
    } else {
      _showMessage("الحافظة فاضية", isError: true);
    }
  }

  void _clearInput() {
    setState(() {
      _urlController.clear();
      _videoInfo = null;
      _analyzedUrl = "";
    });
  }

  /// رسالة الخطأ اللي جاية من السيرفر، أو رسالة عامة لو الرد مش مفهوم.
  String _serverError(Object? body, String fallback) {
    try {
      if (body is Map && body['detail'] != null) return body['detail'].toString();
      if (body is String && body.trim().startsWith('{')) {
        final decoded = jsonDecode(body);
        if (decoded is Map && decoded['detail'] != null) return decoded['detail'].toString();
      }
    } catch (_) {}
    return fallback;
  }

  Future<void> _analyzeLink() async {
    final url = _urlController.text.trim();
    if (url.isEmpty || !url.startsWith("http")) {
      _showMessage("حط لينك صحيح يبدأ بـ http", isError: true);
      return;
    }

    FocusScope.of(context).unfocus();
    setState(() {
      _isAnalyzing = true;
      _videoInfo = null;
    });

    try {
      // 90 ثانية لأن السيرفر المجاني ممكن ياخد ~50 ثانية يصحى.
      final response = await http
          .post(
            Uri.parse("$kBaseUrl/extract"),
            headers: {"Content-Type": "application/json"},
            body: jsonEncode({"url": url, "quality": _selectedQuality}),
          )
          .timeout(const Duration(seconds: 90));

      if (!mounted) return;

      if (response.statusCode == 200) {
        final decoded = jsonDecode(utf8.decode(response.bodyBytes));
        setState(() {
          _videoInfo = Map<String, dynamic>.from(decoded as Map);
          _analyzedUrl = url;
        });
      } else {
        _showMessage(
          _serverError(utf8.decode(response.bodyBytes), "مش قادر أجيب الفيديو ده"),
          isError: true,
        );
      }
    } catch (_) {
      if (!mounted) return;
      _showMessage("تعذر الاتصال بالسيرفر. اتأكد من النت وجرب تاني", isError: true);
    } finally {
      if (mounted) setState(() => _isAnalyzing = false);
    }
  }

  Future<void> _startDownload() async {
    if (_videoInfo == null || _analyzedUrl.isEmpty) return;

    setState(() {
      _isDownloading = true;
      _downloadProgress = 0.0;
    });

    String? tempFilePath;

    try {
      var hasAccess = await Gal.hasAccess(toAlbum: true);
      if (!hasAccess) {
        hasAccess = await Gal.requestAccess(toAlbum: true);
      }
      if (!hasAccess) {
        _showMessage("لازم تسمح للتطبيق بالوصول للاستوديو عشان يحفظ الفيديو", isError: true);
        return;
      }

      final tempDir = await getTemporaryDirectory();
      final fileName = "ROUBO_${DateTime.now().millisecondsSinceEpoch}.mp4";
      tempFilePath = "${tempDir.path}/$fileName";

      final downloadUrl = Uri.parse("$kBaseUrl/download").replace(
        queryParameters: {"url": _analyzedUrl, "quality": _selectedQuality},
      ).toString();

      final dio = Dio(BaseOptions(
        connectTimeout: const Duration(seconds: 90),
        receiveTimeout: const Duration(minutes: 5),
      ));

      // محاولة واحدة + إعادة محاولة لو السيرفر كان لسه صاحي.
      var attempts = 0;
      while (true) {
        attempts++;
        try {
          await dio.download(
            downloadUrl,
            tempFilePath,
            onReceiveProgress: (received, total) {
              if (!mounted) return;
              setState(() {
                _downloadProgress = total > 0 ? received / total : 0.0;
              });
            },
          );
          break;
        } on DioException catch (e) {
          final status = e.response?.statusCode ?? 0;
          final retryable = status == 0 || status == 502 || status == 504 || status == 429;
          if (retryable && attempts < 2) {
            await Future<void>.delayed(const Duration(seconds: 3));
            continue;
          }
          _showMessage(
            _serverError(e.response?.data, "فشل تنزيل الفيديو، جرب تاني"),
            isError: true,
          );
          return;
        }
      }

      final file = File(tempFilePath);
      if (!await file.exists() || await file.length() < 1024) {
        _showMessage("الملف اللي وصل ناقص، جرب تاني", isError: true);
        return;
      }

      await Gal.putVideo(tempFilePath, album: 'ROUBO');

      if (!mounted) return;
      setState(() {
        _downloadHistory.insert(0, {
          "title": (_videoInfo?['title'] ?? "فيديو ROUBO").toString(),
          "platform": (_videoInfo?['platform'] ?? "Social").toString(),
          "resolution": (_videoInfo?['resolution'] ?? "${_selectedQuality}p").toString(),
        });
      });

      _showMessage("تم حفظ الفيديو في الاستوديو بنجاح");
    } catch (_) {
      if (mounted) _showMessage("فشل حفظ الفيديو، جرب تاني", isError: true);
    } finally {
      if (tempFilePath != null) {
        try {
          final tempFile = File(tempFilePath);
          if (await tempFile.exists()) await tempFile.delete();
        } catch (_) {}
      }
      if (mounted) setState(() => _isDownloading = false);
    }
  }

  void _showMessage(String msg, {bool isError = false}) {
    if (!mounted) return;
    ScaffoldMessenger.of(context).showSnackBar(
      SnackBar(
        content: Text(
          msg,
          textDirection: TextDirection.rtl,
          style: const TextStyle(color: Colors.white, fontWeight: FontWeight.w600),
        ),
        backgroundColor: isError ? Colors.redAccent.shade700 : const Color(0xFF00BFA5),
        behavior: SnackBarBehavior.floating,
        shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(12)),
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    return Directionality(
      textDirection: TextDirection.rtl,
      child: Scaffold(
        appBar: AppBar(
          backgroundColor: Colors.transparent,
          elevation: 0,
          centerTitle: true,
          title: ShaderMask(
            shaderCallback: (bounds) => const LinearGradient(
              colors: [Color(0xFF7B61FF), Color(0xFF00E5FF)],
            ).createShader(bounds),
            child: const Text(
              "ROUBO",
              style: TextStyle(
                fontSize: 30,
                fontWeight: FontWeight.w900,
                letterSpacing: 3,
                color: Colors.white,
              ),
            ),
          ),
        ),
        body: SingleChildScrollView(
          padding: const EdgeInsets.all(20),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              Container(
                padding: const EdgeInsets.all(14),
                decoration: BoxDecoration(
                  gradient: LinearGradient(
                    colors: [
                      const Color(0xFF7B61FF).withOpacity(0.15),
                      const Color(0xFF00E5FF).withOpacity(0.08),
                    ],
                  ),
                  borderRadius: BorderRadius.circular(16),
                  border: Border.all(color: const Color(0xFF7B61FF).withOpacity(0.3)),
                ),
                child: const Column(
                  children: [
                    Text(
                      "تحميل الفيديوهات بالجودة الأصلية",
                      style: TextStyle(fontWeight: FontWeight.bold, fontSize: 15),
                    ),
                    SizedBox(height: 6),
                    Text(
                      "TikTok • Instagram • وأكتر",
                      style: TextStyle(color: Colors.white70, fontSize: 12),
                      textDirection: TextDirection.ltr,
                    ),
                  ],
                ),
              ),
              const SizedBox(height: 22),
              Container(
                decoration: BoxDecoration(
                  color: const Color(0xFF141720),
                  borderRadius: BorderRadius.circular(16),
                  border: Border.all(color: Colors.white12),
                ),
                child: TextField(
                  controller: _urlController,
                  textDirection: TextDirection.ltr,
                  style: const TextStyle(color: Colors.white, fontSize: 14),
                  decoration: InputDecoration(
                    hintText: "الصق رابط الفيديو هنا...",
                    hintTextDirection: TextDirection.rtl,
                    hintStyle: const TextStyle(color: Colors.white38),
                    border: InputBorder.none,
                    contentPadding: const EdgeInsets.symmetric(horizontal: 16, vertical: 16),
                    prefixIcon: _urlController.text.isNotEmpty
                        ? IconButton(
                            icon: const Icon(Icons.close, color: Colors.white54),
                            onPressed: _clearInput,
                          )
                        : null,
                    suffixIcon: IconButton(
                      icon: const Icon(Icons.content_paste_rounded, color: Color(0xFF00E5FF)),
                      onPressed: _pasteClipboard,
                      tooltip: "لصق",
                    ),
                  ),
                  onChanged: (_) => setState(() {}),
                ),
              ),
              const SizedBox(height: 18),
              Container(
                padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 10),
                decoration: BoxDecoration(
                  color: const Color(0xFF141720),
                  borderRadius: BorderRadius.circular(16),
                ),
                child: Row(
                  mainAxisAlignment: MainAxisAlignment.spaceBetween,
                  children: [
                    const Row(
                      children: [
                        Icon(Icons.hd_rounded, color: Color(0xFF7B61FF)),
                        SizedBox(width: 8),
                        Text("دقة التحميل:", style: TextStyle(fontSize: 15, fontWeight: FontWeight.bold)),
                      ],
                    ),
                    SegmentedButton<String>(
                      style: ButtonStyle(
                        backgroundColor: WidgetStateProperty.resolveWith<Color>(
                          (states) => states.contains(WidgetState.selected)
                              ? const Color(0xFF7B61FF)
                              : Colors.transparent,
                        ),
                      ),
                      segments: const [
                        ButtonSegment(value: "720", label: Text("720p")),
                        ButtonSegment(value: "1080", label: Text("1080p")),
                      ],
                      selected: {_selectedQuality},
                      onSelectionChanged: (val) {
                        setState(() => _selectedQuality = val.first);
                      },
                    ),
                  ],
                ),
              ),
              const SizedBox(height: 20),
              SizedBox(
                height: 54,
                child: ElevatedButton(
                  onPressed: _isAnalyzing ? null : _analyzeLink,
                  style: ElevatedButton.styleFrom(
                    backgroundColor: const Color(0xFF7B61FF),
                    shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(16)),
                    elevation: 4,
                  ),
                  child: _isAnalyzing
                      ? const SizedBox(
                          height: 24,
                          width: 24,
                          child: CircularProgressIndicator(color: Colors.white, strokeWidth: 2.5),
                        )
                      : const Text(
                          "جلب الفيديو",
                          style: TextStyle(fontSize: 18, fontWeight: FontWeight.bold, color: Colors.white),
                        ),
                ),
              ),
              const SizedBox(height: 24),
              if (_videoInfo != null)
                Container(
                  padding: const EdgeInsets.all(16),
                  decoration: BoxDecoration(
                    color: const Color(0xFF141720),
                    borderRadius: BorderRadius.circular(20),
                    border: Border.all(color: const Color(0xFF7B61FF).withOpacity(0.4)),
                  ),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      if ((_videoInfo!['thumbnail'] ?? "").toString().isNotEmpty)
                        ClipRRect(
                          borderRadius: BorderRadius.circular(14),
                          child: Image.network(
                            _videoInfo!['thumbnail'].toString(),
                            height: 190,
                            width: double.infinity,
                            fit: BoxFit.cover,
                            errorBuilder: (_, __, ___) => Container(
                              height: 120,
                              color: Colors.black26,
                              child: const Center(
                                child: Icon(Icons.video_library, size: 48, color: Colors.white38),
                              ),
                            ),
                          ),
                        ),
                      const SizedBox(height: 14),
                      Text(
                        (_videoInfo!['title'] ?? "فيديو جاهز للتحميل").toString(),
                        maxLines: 2,
                        overflow: TextOverflow.ellipsis,
                        style: const TextStyle(fontSize: 16, fontWeight: FontWeight.bold),
                      ),
                      const SizedBox(height: 10),
                      Wrap(
                        spacing: 8,
                        runSpacing: 8,
                        children: [
                          _buildBadge((_videoInfo!['platform'] ?? "Social").toString(), const Color(0xFF7B61FF)),
                          _buildBadge((_videoInfo!['resolution'] ?? "${_selectedQuality}p").toString(), const Color(0xFF00BFA5)),
                          if (_videoInfo!['filesize_mb'] != null)
                            _buildBadge("${_videoInfo!['filesize_mb']} ميجا", const Color(0xFF00E5FF)),
                        ],
                      ),
                      const SizedBox(height: 18),
                      if (_isDownloading)
                        Column(
                          children: [
                            ClipRRect(
                              borderRadius: BorderRadius.circular(8),
                              child: LinearProgressIndicator(
                                value: _downloadProgress > 0 ? _downloadProgress : null,
                                minHeight: 10,
                                backgroundColor: Colors.white12,
                                color: const Color(0xFF00E5FF),
                              ),
                            ),
                            const SizedBox(height: 8),
                            Text(
                              _downloadProgress > 0
                                  ? "جاري الحفظ في الاستوديو: ${(_downloadProgress * 100).toStringAsFixed(0)}%"
                                  : "السيرفر بيجهز الفيديو...",
                              style: const TextStyle(color: Color(0xFF00E5FF), fontWeight: FontWeight.bold),
                            ),
                          ],
                        )
                      else
                        SizedBox(
                          width: double.infinity,
                          height: 50,
                          child: ElevatedButton.icon(
                            onPressed: _startDownload,
                            icon: const Icon(Icons.download_for_offline_rounded, color: Colors.black),
                            label: const Text(
                              "حفظ في الاستوديو الآن",
                              style: TextStyle(fontSize: 16, fontWeight: FontWeight.bold, color: Colors.black),
                            ),
                            style: ElevatedButton.styleFrom(
                              backgroundColor: const Color(0xFF00E5FF),
                              shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(14)),
                            ),
                          ),
                        ),
                    ],
                  ),
                ),
              if (_downloadHistory.isNotEmpty) ...[
                const SizedBox(height: 28),
                const Text(
                  "التحميلات المكتملة",
                  style: TextStyle(fontSize: 16, fontWeight: FontWeight.bold, color: Colors.white70),
                ),
                const SizedBox(height: 10),
                ..._downloadHistory.map(
                  (item) => Container(
                    margin: const EdgeInsets.only(bottom: 8),
                    padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 10),
                    decoration: BoxDecoration(
                      color: const Color(0xFF141720),
                      borderRadius: BorderRadius.circular(12),
                    ),
                    child: Row(
                      children: [
                        const Icon(Icons.check_circle, color: Color(0xFF00BFA5), size: 20),
                        const SizedBox(width: 10),
                        Expanded(
                          child: Text(
                            item['title'] ?? '',
                            maxLines: 1,
                            overflow: TextOverflow.ellipsis,
                            style: const TextStyle(fontSize: 13),
                          ),
                        ),
                        const SizedBox(width: 8),
                        Text(
                          item['resolution'] ?? '',
                          style: const TextStyle(color: Color(0xFF00E5FF), fontSize: 12, fontWeight: FontWeight.bold),
                        ),
                      ],
                    ),
                  ),
                ),
              ],
              const SizedBox(height: 24),
              const Text(
                "ملاحظة: أول طلب بعد فترة سكون على السيرفر المجاني ممكن ياخد لحد ~50 ثانية.",
                textAlign: TextAlign.center,
                style: TextStyle(color: Colors.white38, fontSize: 11),
              ),
            ],
          ),
        ),
      ),
    );
  }

  Widget _buildBadge(String text, Color color) {
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
      decoration: BoxDecoration(
        color: color.withOpacity(0.2),
        borderRadius: BorderRadius.circular(8),
        border: Border.all(color: color.withOpacity(0.5)),
      ),
      child: Text(
        text,
        style: TextStyle(color: color, fontWeight: FontWeight.bold, fontSize: 12),
      ),
    );
  }
}
