<?php
// Fill in on the server. Never commit the real secret or password.
return [
    // A long random string, the same as MAIL_RELAY_KEY on Render (32+ characters).
    'secret' => '',
    // A real mailbox on this hosting (create it in cPanel → Email Accounts).
    'from_email' => 'noreply@bonovela.com',
    'from_name' => 'Bonovela',
    // The relay logs in to the hosting's mail server as that mailbox, like a
    // mail app. If localhost fails, use the server from cPanel → Email
    // Accounts → Connect Devices (e.g. mail.bonovela.com).
    'smtp_host' => 'localhost',
    'smtp_port' => 465,
    'smtp_user' => 'noreply@bonovela.com',
    'smtp_password' => '',
];
