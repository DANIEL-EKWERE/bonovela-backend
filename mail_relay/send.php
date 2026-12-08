<?php
/**
 * Bonovela mail relay — runs on the Truehost (cPanel) hosting for bonovela.com.
 *
 * Render's free plan blocks SMTP, so Django POSTs each email here over HTTPS
 * and this script hands it to the hosting's own mail server.
 *
 * Install: upload this folder to public_html/mail-relay/ and set the secret in
 * config.php (the same value as MAIL_RELAY_KEY on Render).
 *
 * Request: POST JSON {to, subject, text, html?, from_name?, reply_to?}
 *          header X-Relay-Key: <secret>
 * Reply:   {"ok": true} or {"ok": false, "error": "..."} with a 4xx/5xx status.
 */

header('Content-Type: application/json');

function reply($status, $data) {
    http_response_code($status);
    echo json_encode($data);
    exit;
}

$config = require __DIR__ . '/config.php';
if ($_SERVER['REQUEST_METHOD'] !== 'POST') {
    reply(405, ['ok' => false, 'error' => 'POST only']);
}
if (empty($config['secret']) || strlen($config['secret']) < 32
        || !hash_equals($config['secret'], $_SERVER['HTTP_X_RELAY_KEY'] ?? '')) {
    reply(403, ['ok' => false, 'error' => 'Bad relay key']);
}

$in = json_decode(file_get_contents('php://input'), true);
$to = $in['to'] ?? [];
$to = is_array($to) ? $to : [$to];
$subject = trim($in['subject'] ?? '');
$text = $in['text'] ?? '';
$html = $in['html'] ?? '';
if (!$to || count($to) > 5 || $subject === '' || ($text === '' && $html === '')) {
    reply(400, ['ok' => false, 'error' => 'Need 1-5 recipients, a subject and a body']);
}
foreach ($to as $address) {
    if (!filter_var($address, FILTER_VALIDATE_EMAIL)) {
        reply(400, ['ok' => false, 'error' => "Invalid recipient: $address"]);
    }
}

// Headers: no line breaks may come from the request (header injection).
$clean = function ($s) { return trim(str_replace(["\r", "\n"], ' ', (string) $s)); };
$mime = function ($s) { return '=?UTF-8?B?' . base64_encode($s) . '?='; };

// The sender address is fixed here, so the relay can't be used to spoof others.
$fromName = $clean($in['from_name'] ?? '') ?: $config['from_name'];
$headers = [
    'From: ' . $mime($fromName) . ' <' . $config['from_email'] . '>',
    'MIME-Version: 1.0',
    'X-Mailer: Bonovela relay',
];
$replyTo = $clean($in['reply_to'] ?? '');
if ($replyTo && filter_var($replyTo, FILTER_VALIDATE_EMAIL)) {
    $headers[] = "Reply-To: $replyTo";
}

$part = function ($type, $body) {
    return "Content-Type: $type; charset=UTF-8\r\nContent-Transfer-Encoding: base64\r\n\r\n"
        . chunk_split(base64_encode($body));
};
if ($html !== '') {
    $boundary = 'bv_' . bin2hex(random_bytes(12));
    $headers[] = "Content-Type: multipart/alternative; boundary=\"$boundary\"";
    $body = "--$boundary\r\n" . $part('text/plain', $text ?: strip_tags($html))
        . "--$boundary\r\n" . $part('text/html', $html) . "--$boundary--\r\n";
} else {
    $headers[] = 'Content-Type: text/plain; charset=UTF-8';
    $headers[] = 'Content-Transfer-Encoding: base64';
    $body = chunk_split(base64_encode($text));
}

$ok = mail(implode(', ', $to), $mime($clean($subject)), $body, implode("\r\n", $headers),
           '-f' . $config['from_email']);
$ok ? reply(200, ['ok' => true]) : reply(502, ['ok' => false, 'error' => 'The mail server refused the message']);
