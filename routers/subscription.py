import base64
import datetime
import uuid
import re
import jwt
import json

from typing import Any

from flask import Blueprint, Response, render_template, request, redirect

from db.models import User, UserNew
from db.repository.users import UsersRepository
from db.repository.sale_invoices_in_progress import SaleInvoicesInProgressRepository
from db.repository.servers import ServersRepository
from db.repository.users_new import UsersNewRepository
from db.enums import Protocols
from db.repository.devices import Devices

from config_loader import read_config
from core.security import get_jwt_secret

from methods.payment.provider import get_link_payment, is_trybit_configured
from methods.manager_users import (
    ServerProvisioningError,
    UserControl,
    get_current_user,
    get_link_subscription
)
from methods.announce import Annonce
from methods.incy_routing import getIncyRoutingHeader
from methods.xray_subscription import build_subscription_payload

from connect import logging

sub = Blueprint('sub', __name__, url_prefix='/sub')

_PROTOCOL_DISPLAY: dict[int, str] = {
    Protocols.xray.value: "Xray",
    Protocols.amneziawg.value: "AmneziaWG"
}
_EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _build_vless_troubleshoot_config(server_link: str) -> dict[str, Any] | str:
    if server_link.startswith("vless://"):
        return server_link
  
    server_link = json.loads(server_link)

    if "outbounds" not in server_link:
        return server_link
    
    return {
        "type": "vless",
        "server": server_link["outbounds"][0]['settings']['vnext'][0]['address'],
        "server_port": server_link["outbounds"][0]['settings']['vnext'][0]['port'],
        "uuid": server_link["outbounds"][0]['settings']['vnext'][0]['users'][0]['id'],
        "flow": server_link["outbounds"][0]['settings']['vnext'][0]['users'][0]['flow'],
        "tls": {
            "enabled": True,
            "server_name": server_link["outbounds"][0]['streamSettings']['realitySettings']['serverName'],
            "utls": {
                "enabled": True,
                "fingerprint": "firefox"
            },
            "reality": {
                "enabled": True,
                "public_key": server_link["outbounds"][0]['streamSettings']['realitySettings']['publicKey'],
                "short_id": server_link["outbounds"][0]['streamSettings']['realitySettings']['shortId']
            }
        }
    }


def _build_router_server_options(
    subscription_rows: list[tuple[int, str]]
) -> list[dict[str, Any]]:
    options: list[dict[str, Any]] = []
    seen_server_ids: set[int] = set()
    ordered_ids: list[int] = []
    links_by_id: dict[int, str] = {}
    for server_id, server_link in subscription_rows:
        normalized_server_id = int(server_id)
        if normalized_server_id in seen_server_ids or not server_link:
            continue
        seen_server_ids.add(normalized_server_id)
        ordered_ids.append(normalized_server_id)
        links_by_id[normalized_server_id] = str(server_link)
    if not ordered_ids:
        return options
    with ServersRepository() as server_rep:
        servers = server_rep.get_by_ids(ordered_ids)
    names_by_id = {int(server.id): server.name for server in servers}
    for server_id in ordered_ids:
        options.append(
            {
                "server_id": server_id,
                "name": names_by_id.get(server_id, f"Сервер {server_id}"),
                "vless_manual_config": _build_vless_troubleshoot_config(
                    links_by_id[server_id]
                ),
            }
        )
    return options


def _decode_token(raw_jwt: str) -> dict[str, Any]:
    config = read_config()
    return jwt.decode(
        raw_jwt,
        get_jwt_secret(),
        algorithms=[config['JWT'].get('algoritm')]
    )

@sub.route('/')
def _() -> Response:
    """
    Return subscription data payload and metadata headers.
    ---
    tags:
      - Subscription
    parameters:
      - in: query
        name: jwt
        required: false
        type: string
      - in: query
        name: token
        required: false
        type: string
        description: Alternative token parameter when jwt is absent.
    responses:
      200:
        description: Base64-encoded subscription body with profile headers.
    """
    conf = read_config()

    raw_jwt = request.args.get('jwt', request.args.get('token'))
    if not raw_jwt:
        return Response("Token is required", status=400)
    raw_jwt = raw_jwt.strip()
    payload = _decode_token(raw_jwt)

    with UsersRepository() as user_rep:
        user, subscription_rows = user_rep.get_subscription_payload_by_telegram_id(
            payload['telegram_id']
        )
    if user is None:
        return Response("User not found", status=404)
    if user.server_link:
        primary_row = (int(user.server_id), user.server_link)
        if all(server_id != primary_row[0] for server_id, _link in subscription_rows):
            subscription_rows.append(primary_row)
    headers = {
        "subscription-userinfo": f"expire={int(user.exit_date.timestamp())};",
        "profile-update-interval": 1,
        "profile-web-page-url": f"https://{conf['BaseConfig'].get('host')}/sub/home?token={raw_jwt}",
        "profile-title": "base64:0JLRi9Cz0L7QtNC90YvQuSBWUE4=",
        "announce": Annonce.get_header_value(),
        "routing": getIncyRoutingHeader(),
        "Cache-Control": "private, max-age=60",
    }
    subscription_body = build_subscription_payload(subscription_rows)
    subscription_data = base64.b64encode(subscription_body.encode("utf-8")).decode("utf-8")
    if user.protocol == Protocols.amneziawg.value:
        headers['announce'] = "The AmnesiaWG protocol is selected in the profile. Download the AmnesiaWG app and set it up.".encode("ascii")
        subscription_data = None
    return Response(
        subscription_data,
        headers=headers
    )


@sub.route('/mobile')
def linkIphone() -> Response:
    """
    Build mobile deep link for subscription import.
    ---
    tags:
      - Subscription
    parameters:
      - in: query
        name: token
        required: true
        type: string
    responses:
      302:
        description: Redirect to app deep link.
      200:
        description: Manual setup hint for unsupported devices.
    """

    request.headers.get('User-Agent')
    device_client: str = (request.headers.get('User-Agent').split("(")[1]).split(";")[0]

    match device_client:
        
        case Devices.iphone.value | Devices.macintosh.value | Devices.android.value:
            deeplink_start = 'happ://crypt/'

        case Devices.windows.value:
            deeplink_start = 'hiddify://import/'

        case _:
            return Response('Воспользуйтесь ручной настройкой')
    
    raw_jwt = request.args.get('token').strip()
    data_from_jwt = _decode_token(raw_jwt)
    
    link: str = get_link_subscription(data_from_jwt['telegram_id'])

    return redirect(deeplink_start + link)


@sub.route('/home')
def home_page() -> Response:
    """
    Render user subscription dashboard.
    ---
    tags:
      - Subscription
    parameters:
      - in: query
        name: token
        required: true
        type: string
    responses:
      200:
        description: Personal subscription page.
    """
    
    config = read_config()
    raw_jwt = request.args.get('token').strip()
    email = None
    data_from_jwt = _decode_token(raw_jwt)
    with UsersRepository() as user_rep:
        user, subscription_rows = user_rep.get_subscription_payload_by_telegram_id(
            data_from_jwt['telegram_id']
        )
    if user is None:
        return Response("User not found", status=404)
    if not subscription_rows and user.server_link:
        subscription_rows = [(int(user.server_id), user.server_link)]
    router_server_options = _build_router_server_options(subscription_rows)
    server_names = [option["name"] for option in router_server_options]
    is_admin = False
    with UsersNewRepository() as users_new_repo:
        users_new: UserNew | None = users_new_repo.get_by_id(data_from_jwt['telegram_id'])
        if users_new:
            email = users_new.email
            is_admin = email.strip().lower() == config['BaseConfig'].get('admin_email')
    aw: bool = user.protocol == Protocols.amneziawg.value
    sub_link = f"incy://add/https://kuzmos.ru/sub?token={raw_jwt}"
    param_aw = ""
    if aw:
        param_aw = f"?aw={aw}"

    app_link = f"/download_app{param_aw}"
    pay_link = f"/sub/pay?token={raw_jwt}&month=1"
    month_price = config['Price'].getint('RUB')

    link: str = get_link_subscription(data_from_jwt['telegram_id'])
    protocol_name = _PROTOCOL_DISPLAY.get(user.protocol, str(user.protocol))
    subscription_exit: bool = user.exit_date > datetime.datetime.now()
    referal_code: str = f'https://{config["BaseConfig"].get("host")}?referal={user.telegram_id}'
    subscription_body = build_subscription_payload(subscription_rows)
    vless_manual_config = _build_vless_troubleshoot_config(subscription_body or user.server_link)
    default_router_server_id = int(user.server_id)
    if not any(
        option["server_id"] == default_router_server_id
        for option in router_server_options
    ) and router_server_options:
        default_router_server_id = int(router_server_options[0]["server_id"])
    announce_text = Annonce.get_text()
    
    return Response(
        render_template(
            'sub_home.html',
            sub_link=sub_link,
            app_link=app_link,
            pay_link=pay_link,
            month_price=month_price,
            server_name=" / ".join(server_names) if server_names else "",
            user=user,
            sub_url_manual=link,
            token=raw_jwt,
            protocol_name=protocol_name,
            subscription_exit=subscription_exit,
            email=email,
            is_admin=is_admin,
            referal_code=referal_code,
            vless_manual_config=vless_manual_config,
            router_server_options=router_server_options,
            default_router_server_id=default_router_server_id,
            announce_text=announce_text,
            crypto_payment_enabled=is_trybit_configured(),
        )
    )


@sub.route('/update_after_transfer')
def update_after_transfer() -> Response:
    """
    Remind user to refresh subscription after server transfer.
    ---
    tags:
      - Subscription
    parameters:
      - in: query
        name: token
        required: true
        type: string
    responses:
      200:
        description: Update subscription reminder page.
    """
    raw_jwt = request.args.get('token', '').strip()
    if not raw_jwt:
        return Response("Token is required", status=400)

    return Response(
        render_template(
            'sub_update_after_transfer.html',
            token=raw_jwt,
        )
    )


@sub.route('/transfer_other_server')
def transfer_other_server() -> Response:
    """
    Move user to another available server.
    ---
    tags:
      - Subscription
    parameters:
      - in: query
        name: token
        required: true
        type: string
    responses:
      302:
        description: Redirect back to subscription home.
      503:
        description: No available server accepted the user.
    """

    raw_jwt = request.args.get('token').strip()
    user: User = get_current_user()

    user_control = UserControl(user.telegram_id)
    try:
        user_control.transfer_to_free_server()
    except ServerProvisioningError as error:
        logging.error(
            "Failed to transfer user %s to another server: %s",
            user.telegram_id,
            error
        )
        return Response(
            "Не удалось сменить сервер, попробуйте позже",
            status=503
        )

    return redirect(f"/sub/update_after_transfer?token={raw_jwt}")


@sub.route('/pay')
def payment() -> Response:
    """
    Start payment flow and redirect to payment provider.
    ---
    tags:
      - Subscription
    parameters:
      - in: query
        name: token
        required: true
        type: string
      - in: query
        name: month
        required: false
        type: integer
      - in: query
        name: gift
        required: false
        type: integer
        description: 1 for gift purchase.
      - in: query
        name: gift_email
        required: false
        type: string
      - in: query
        name: provider
        required: false
        type: string
        description: Payment provider (yoomoney or trybit).
    responses:
      302:
        description: Redirect to payment URL.
      400:
        description: Invalid month count or gift recipient email.
    """

    label = str(uuid.uuid4())
    raw_jwt = request.args.get('token').strip()

    month_raw = request.args.get('month', '1').strip()
    try:
        count_month = int(month_raw)
    except ValueError:
        return Response("Invalid month count", status=400)
    if count_month < 1:
        return Response("Month count must be greater than 0", status=400)

    is_gift = request.args.get('gift', '0').strip() == '1'
    gift_email = request.args.get('gift_email', '').strip().lower()
    data_from_jwt = _decode_token(raw_jwt)

    if is_gift and not _EMAIL_PATTERN.fullmatch(gift_email):
        return Response("Invalid recipient email", status=400)

    with ServersRepository() as servers_repo:
        very_free_server_id = servers_repo.get_very_free_server()

    with SaleInvoicesInProgressRepository() as siip_repo:
        siip_repo.add_sale_invoice(
            label,
            data_from_jwt['telegram_id'],
            very_free_server_id,
            count_month,
            is_gift=is_gift,
            gift_recipient_email=gift_email if is_gift else None
        )

    link = get_link_payment(
        label,
        count_month,
        provider=request.args.get("provider"),
    )

    return redirect(
        link
    )


@sub.route("/transfer_protocol")
def transfer_protocol() -> Response:
    """
    Switch user protocol between Xray and AmneziaWG.
    ---
    tags:
      - Subscription
    parameters:
      - in: query
        name: token
        required: true
        type: string
    responses:
      302:
        description: Redirect back to subscription home.
    """

    raw_jwt = request.args.get('token').strip()
    user: User = get_current_user()
    match user.protocol:
        case Protocols.xray.value:
            new_protocol = Protocols.amneziawg
        case Protocols.amneziawg.value:
            new_protocol = Protocols.xray

    user_control = UserControl(user.telegram_id)
    user_control.update_protocol(new_protocol)
    
    return redirect(f'/sub/home?token={raw_jwt}')


@sub.route('/resume')
def resume() -> Response:
    """
    Resume suspended subscription.
    ---
    tags:
      - Subscription
    parameters:
      - in: query
        name: token
        required: true
        type: string
    responses:
      302:
        description: Redirect back to subscription home.
    """
    raw_jwt = request.args.get('token').strip()
    user: User = get_current_user()

    user_control = UserControl(user.telegram_id)
    user_control.add(user.server_id)

    return redirect(f'/sub/home?token={raw_jwt}')