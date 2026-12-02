import json
import datetime
from django.shortcuts import render
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.http import JsonResponse
from django.db import transaction
from django.db.models import Q
from core.models import AppSetting, Buyer, KnittingOrder, KnittingColor, KnittingSize, KnittingYarn, KnittingYarnLot, PageApprover, SystemNotification, YarnReceive

@login_required(login_url='login')
def knitting_order_entry_view(request):
    size_settings = AppSetting.objects.filter(key__istartswith='Size_temp_')
    size_templates = {s.key: [sz.strip() for sz in s.value.split(',')] for s in size_settings}
    buyers = list(Buyer.objects.filter(is_active=True).values_list('buyer_name', flat=True))
    
    op_setting = AppSetting.objects.filter(key='quick_operations').first()
    quick_ops = [op.strip() for op in op_setting.value.split(',')] if op_setting else ['Body', 'Neck', 'Piping', 'Waistband']
    
    gauge_setting = AppSetting.objects.filter(key='machine_gauges').first()
    gauges = [g.strip() for g in gauge_setting.value.split(',')] if gauge_setting else ['3G', '5G', '7G', '12G', '14G']
    
    prefix_obj = AppSetting.objects.filter(key='job_prefix').first()
    job_prefix = prefix_obj.value.strip() if prefix_obj else 'PSL'
    current_year = datetime.date.today().strftime('%y')
    
    last_order = KnittingOrder.objects.filter(job_no__startswith=f"{job_prefix}-{current_year}-").order_by('-id').first()
    new_seq = int(last_order.job_no.split('-')[-1]) + 1 if last_order else 1
    new_job_sequence = f"{new_seq:05d}"

    context = {
        'size_templates_json': json.dumps(size_templates), 'buyers_json': json.dumps(buyers),
        'gauges_json': json.dumps(gauges), 'quick_ops': quick_ops,
        'job_prefix': job_prefix, 'current_year': current_year, 'new_job_sequence': new_job_sequence,
    }
    return render(request, 'knitting_order_entry.html', context)

@login_required
def search_knitting_job_ajax(request):
    query = request.GET.get('q', '').strip()
    if len(query) >= 2:
        orders = KnittingOrder.objects.filter(
            Q(job_no__icontains=query) | Q(buyer__buyer_name__icontains=query) | 
            Q(style_no__icontains=query) | Q(po_numbers__icontains=query) | Q(colors__color_name__icontains=query)
        ).distinct().order_by('-created_at')[:15]
        
        results = [{
            'sys_id': o.system_id, 'job_no': o.job_no, 'buyer': o.buyer.buyer_name, 'style': o.style_no, 'status': o.status,
            'pos': o.po_numbers, 'colors': ", ".join([c.color_name for c in o.colors.all()])
        } for o in orders]
    else:
        results = []
    return JsonResponse(results, safe=False)

def to_f(v):
    try: return float(v)
    except: return 0.0

def to_i(v):
    try: return int(v)
    except: return 0

@login_required
@transaction.atomic
def save_knitting_order_ajax(request):
    if request.method == 'POST':
        try:
            data = json.loads(request.body)
            
            # --- SMART VALIDATION: Check against existing Yarn Receives ---
            job_no = data.get('job_no')
            for c_data in data.get('colors', []):
                for y_data in c_data.get('yarns', []):
                    for l_data in y_data.get('lots', []):
                        new_alloc_lbs = to_f(l_data.get('lbs'))
                        rcv_record = YarnReceive.objects.filter(
                            job_no=job_no,
                            color=c_data.get('name'),
                            yarn_name=y_data.get('name'),
                            lot_name=l_data.get('lotName')
                        ).first()
                        
                        if rcv_record and new_alloc_lbs < float(rcv_record.total_received_lbs):
                            return JsonResponse({
                                'status': 'error', 
                                'message': f"Logic Error!\n\nLot: '{l_data.get('lotName')}' ({y_data.get('name')})\nAlready Received: {float(rcv_record.total_received_lbs)} Lbs\nNew Allocation: {new_alloc_lbs} Lbs\n\nYou cannot reduce allocation below the already received quantity. Please reduce the received quantity from 'Yarn Receive' page first."
                            })
            # --- END OF VALIDATION ---

            buyer, _ = Buyer.objects.get_or_create(buyer_name=data.get('buyer_name'), defaults={'is_active': True})
            
            sys_id = data.get('system_id', '')
            order = KnittingOrder.objects.filter(system_id=sys_id).first() if sys_id else None
            is_new = False
            major_changed = []
            old_status = ""
            
            if order:
                old_status = order.status
                
                # --- CHECK TOP-LEVEL FIELDS (These will trigger Pending and Highlight) ---
                if str(order.job_no or '') != str(data.get('job_no', '')): major_changed.append('job_sequence')
                if str(order.buyer.buyer_name or '') != str(buyer.buyer_name or ''): major_changed.append('m_buyer')
                if str(order.style_no or '') != str(data.get('style_no', '')): major_changed.append('m_style')
                if str(order.po_numbers or '') != str(data.get('po_list', '')): major_changed.append('m_po')
                
                # ম্যাজিক ১: Plan % এর হাইলাইট বাগ ফিক্স (ফ্লোট কনভার্সন)
                if to_f(order.plan_pct) != to_f(data.get('plan_pct', 0)): major_changed.append('m_planPct')
                if str(order.gauge or '') != str(data.get('gauge', '')): major_changed.append('m_gauge')
                
                # ম্যাজিক ২: আপনার কথামতো KCD Date, Pack Type, Lot Rule, Body Wt, Yarn Consumption
                # এইগুলো চেক থেকে পুরোপুরি বাদ দেওয়া হয়েছে। তাই এগুলো এডিট করলে Pending-এ যাবে না।
                
                # --- CHECK SIZE MATRIX & COLOR ---
                if to_i(order.total_order_qty) != to_i(data.get('total_order_qty')) or to_i(order.total_plan_qty) != to_i(data.get('total_plan_qty')):
                    major_changed.append('size_matrix')
                
                old_colors = list(order.colors.all().order_by('id'))
                new_colors = data.get('colors', [])
                
                if len(old_colors) != len(new_colors):
                    major_changed.append('size_matrix')
                
                for c_idx, c_data in enumerate(new_colors):
                    if c_idx < len(old_colors):
                        old_c = old_colors[c_idx]
                        if str(old_c.color_name or '') != str(c_data.get('name', '')):
                            major_changed.append('currColorName')
                            major_changed.append(f'col_badge_{c_idx}')
                            
                        old_sizes = list(old_c.sizes.all().order_by('sort_order'))
                        new_sizes = c_data.get('sizes', [])
                        
                        if len(old_sizes) != len(new_sizes):
                            major_changed.append('size_matrix')
                            
                        for s_idx, s_data in enumerate(new_sizes):
                            if s_idx < len(old_sizes):
                                old_s = old_sizes[s_idx]
                                if str(old_s.size_name or '') != str(s_data.get('name', '')):
                                    major_changed.append(f'sz_name_{c_idx}_{s_idx}')
                                if str(old_s.order_qty or '') != str(s_data.get('oQty', '')):
                                    major_changed.append(f'qty_{c_idx}_{s_idx}')
                                if str(old_s.restricted_qty) != to_i(s_data.get('rQty')):
                                    major_changed.append(f'rqty_{c_idx}_{s_idx}')
                    else:
                        major_changed.append('size_matrix')
                
                # Smart Status Check: Keep Approved if no major changes
                if old_status == 'Approved' and len(major_changed) == 0:
                    order.status = 'Approved'
                    order.changed_fields = "" # Clear highlights
                else:
                    order.status = 'Pending'
                    order.changed_fields = ",".join(major_changed)
                    
                order.colors.all().delete()
            else:
                is_new = True
                last_sys = KnittingOrder.objects.order_by('-id').first()
                new_sys_id = f"{(int(last_sys.system_id) + 1):08d}" if last_sys and last_sys.system_id.isdigit() else "00000001"
                order = KnittingOrder(system_id=new_sys_id, created_by=request.user)

            order.job_no = data['job_no']
            order.buyer = buyer
            order.style_no = data['style_no']
            order.po_numbers = data['po_list']
            order.plan_pct = data['plan_pct']
            order.gauge = data['gauge']
            order.kcd_date = data['kcd_date']
            order.operations = data['operations']
            order.total_color = data['total_color']
            order.total_size = data['total_size']
            order.total_order_qty = data['total_order_qty']
            order.total_plan_qty = data['total_plan_qty']
            order.total_weight_lbs = data['total_lbs']
            order.avg_weight_dz = data['avg_wt']
            
            if is_new:
                order.status = 'Pending'
            
            order.save()

            for col_data in data['colors']:
                frontend_size_map = {str(sz.get('id', '')): str(sz.get('name', '')) for sz in col_data.get('sizes', [])}
                raw_allocs = col_data.get('allocations', {})
                clean_allocs = {}
                for alloc_key, sz_dict in raw_allocs.items():
                    clean_allocs[alloc_key] = {frontend_size_map.get(str(k), str(k)): v for k, v in sz_dict.items()}
                
                col_obj = KnittingColor.objects.create(
                    order=order, 
                    color_name=col_data['name'],
                    pack_type=col_data.get('packType', 'Solid Size'),
                    lot_rule=col_data.get('lotRule', 'Fixed'), # New Lot Rule Field
                    assort_ratio=col_data.get('ratio', ''),
                    lot_allocation_json=json.dumps(clean_allocs)
                )
                
                for sz_data in col_data['sizes']:
                    op_wts = sz_data.get('opWeights', {})
                    body_wt = to_i(op_wts.get('Body', sz_data.get('bodyWt', 0)))
                    
                    KnittingSize.objects.create(
                        color=col_obj, 
                        size_name=sz_data['name'], 
                        order_qty=sz_data['oQty'],
                        plan_qty=sz_data['pQty'],
                        restricted_qty=to_i(sz_data.get('rQty')) if sz_data.get('rQty') else 0, # <-- এই নতুন লাইনটি যোগ করুন
                        body_weight=body_wt,
                        others_weight=0,
                        operation_weights_json=json.dumps(op_wts),
                        size_wt_gm=to_i(sz_data.get('totalWt')),
                        total_lbs=sz_data['lbs'],
                        bundle_qty=int(sz_data.get('bundleQty') or 0), sort_order=sz_data['sort']
                    )
                
                frontend_yarn_map = {}
                
                for y_data in col_data.get('yarns', []):
                    y_obj = KnittingYarn.objects.create(
                        color=col_obj, yarn_name=y_data['name'], 
                        consumption_pct=to_f(y_data.get('consPct')), 
                        allowance_pct=to_f(y_data.get('allowPct')), 
                        req_weight_lbs=to_i(y_data.get('reqLbs')),
                        yarn_type=y_data.get('type', 'Main'),
                        parent_yarn_id=y_data.get('parentId', '') 
                    )
                    frontend_yarn_map[y_data.get('id', '')] = str(y_obj.id)
                    
                    for l_data in y_data.get('lots', []):
                        KnittingYarnLot.objects.create(
                            yarn=y_obj, frontend_id=l_data.get('id', ''),
                            lot_name=l_data['lotName'], allocated_lbs=to_f(l_data.get('lbs'))
                        )
                        
                for y_obj in col_obj.yarns.filter(yarn_type='Support'):
                    if y_obj.parent_yarn_id in frontend_yarn_map:
                        y_obj.parent_yarn_id = frontend_yarn_map[y_obj.parent_yarn_id]
                        y_obj.save()

            if is_new or (not is_new and order.status == 'Pending' and (old_status != 'Pending' or len(major_changed) > 0)):
                approvers = list(PageApprover.objects.filter(page_name__icontains="Knitting").values_list('user_id', flat=True))
                superadmins = list(User.objects.filter(is_superuser=True).values_list('id', flat=True))
                notify_users = set(approvers + superadmins)
                
                notif_title = f"Order Updated: {order.job_no}" if not is_new else f"Order Approval: {order.job_no}"
                notif_msg = f"Buyer: {buyer.buyer_name} (Style: {order.style_no}) requires approval."
                
                for uid in notify_users:
                    SystemNotification.objects.create(user_id=uid, title=notif_title, message=notif_msg, link=f"/production/knitting/order-entry/?load_sys_id={order.system_id}")

            return JsonResponse({'status': 'success', 'is_update': not is_new, 'sys_id': order.system_id})
        except Exception as e:
            return JsonResponse({'status': 'error', 'message': str(e)})
    return JsonResponse({'status': 'error', 'message': 'Invalid Request'})

@login_required
def get_knitting_order_details_ajax(request, sys_id):
    try:
        order = KnittingOrder.objects.get(system_id=sys_id)
        
        colors_data = []
        for c in order.colors.all().order_by('id'):
            sizes = []
            for s in c.sizes.all().order_by('sort_order'):
                op_weights = {}
                if s.operation_weights_json:
                    try: op_weights = json.loads(s.operation_weights_json)
                    except: pass
                if not op_weights and s.body_weight:
                    op_weights['Body'] = s.body_weight
                    
                sizes.append({
                    'name': s.size_name, 'oQty': s.order_qty, 'pQty': s.plan_qty, 
                    'rQty': s.restricted_qty or "",
                    'bodyWt': s.body_weight, 'opWeights': op_weights, 'totalWt': s.size_wt_gm, 
                    'lbs': str(s.total_lbs), 'bundleQty': str(s.bundle_qty) if s.bundle_qty else ""
                })
            
            yarns = []
            for y in c.yarns.all():
                lots = [{'id': l.frontend_id, 'lotName': l.lot_name, 'lbs': str(l.allocated_lbs).rstrip('0').rstrip('.')} for l in y.lots.all()]
                yarns.append({
                    'id': str(y.id),
                    'name': y.yarn_name, 
                    'type': y.yarn_type,
                    'parentId': y.parent_yarn_id,
                    'consPct': str(y.consumption_pct).rstrip('0').rstrip('.') if y.consumption_pct else '', 
                    'allowPct': str(y.allowance_pct).rstrip('0').rstrip('.') if y.allowance_pct else '', 
                    'reqLbs': str(y.req_weight_lbs), 
                    'lots': lots
                })
            
            alloc_data = {}
            if c.lot_allocation_json:
                try: alloc_data = json.loads(c.lot_allocation_json)
                except: pass
                
            colors_data.append({
                'name': c.color_name, 
                'packType': c.pack_type,
                'lotRule': getattr(c, 'lot_rule', 'Fixed'), # Send lotRule
                'ratio': c.assort_ratio,
                'sizes': sizes, 
                'yarns': yarns,
                'allocations': alloc_data
            })

        data = {
            'system_id': order.system_id, 'job_no': order.job_no, 'buyer_name': order.buyer.buyer_name,
            'style_no': order.style_no, 'po_numbers': order.po_numbers, 'plan_pct': order.plan_pct, 'gauge': order.gauge,
            'kcd_date': order.kcd_date.strftime('%Y-%m-%d') if order.kcd_date else '',
            'operations': order.operations, 'status': order.status, 'reject_reason': order.reject_reason,
            'changed_fields': order.changed_fields.split(',') if order.changed_fields else [],
            'colors': colors_data
        }
        return JsonResponse({'status': 'success', 'data': data})
    except Exception as e:
        return JsonResponse({'status': 'error', 'message': str(e)})

@login_required
@transaction.atomic
def knitting_order_action_ajax(request):
    if request.method == 'POST':
        data = json.loads(request.body)
        action = data.get('action')
        
        if action == 'approve_all':
            notifs = SystemNotification.objects.filter(user=request.user, is_read=False)
            for notif in notifs:
                try:
                    job_no = ""
                    if "Order Approval:" in notif.title or "Order Updated:" in notif.title:
                        job_no = notif.title.split(': ')[1]
                    elif "URGENT: Approval Needed for" in notif.title:
                        job_no = notif.title.split('for ')[1]
                    
                    if job_no:
                        KnittingOrder.objects.filter(job_no=job_no).update(status='Approved', changed_fields='')
                        notif.is_read = True
                        notif.save()
                except: pass
            return JsonResponse({'status': 'success', 'msg': 'All pending orders approved!'})
            
        sys_id = data.get('system_id')
        try:
            order = KnittingOrder.objects.get(system_id=sys_id)
            if action == 'approve':
                order.status = 'Approved'
                order.changed_fields = ''
                order.save()
                SystemNotification.objects.filter(user=request.user, link__contains=sys_id).update(is_read=True)
                return JsonResponse({'status': 'success', 'msg': f'{order.job_no} Approved Successfully!'})
            
            elif action == 'reject':
                order.status = 'Rejected'
                order.reject_reason = data.get('reason', '')
                order.save()
                
                if order.created_by:
                    SystemNotification.objects.create(
                        user=order.created_by,
                        title=f"Order Rejected: {order.job_no}",
                        message=f"Reason: {order.reject_reason}",
                        link=f"/production/knitting/order-entry/?load_sys_id={order.system_id}"
                    )
                
                SystemNotification.objects.filter(user=request.user, link__contains=sys_id).update(is_read=True)
                return JsonResponse({'status': 'success', 'msg': f'{order.job_no} Rejected Successfully!'})
            
            elif action == 'hold':
                order.status = 'Hold'
                order.save()
                return JsonResponse({'status': 'success', 'msg': f'{order.job_no} placed on Hold!'})
        except KnittingOrder.DoesNotExist:
            return JsonResponse({'status': 'error', 'msg': 'Order not found!'})

@login_required
def get_knitting_order_list_ajax(request):
    from django.utils import timezone

    try:
        page = int(request.GET.get('page', 1))
        if page < 1:
            page = 1
    except (TypeError, ValueError):
        page = 1

    per_page = 50

    f_sl = request.GET.get('sl', '').strip().lower()
    f_job = request.GET.get('job_no', '').strip()
    f_buyer = request.GET.get('buyer', '').strip()
    f_style = request.GET.get('style', '').strip()
    f_gauge = request.GET.get('gauge', '').strip()
    f_po = request.GET.get('po', '').strip()
    f_color = request.GET.get('color', '').strip()
    f_qty = request.GET.get('order_qty', '').strip().lower()
    f_date = request.GET.get('entry_date', '').strip().lower()
    f_sys_id = request.GET.get('system_id', '').strip()
    f_user = request.GET.get('entry_user', '').strip()

    qs = KnittingOrder.objects.select_related('buyer', 'created_by').prefetch_related('colors').order_by('-id')

    if f_job:
        qs = qs.filter(job_no__icontains=f_job)
    if f_buyer:
        qs = qs.filter(buyer__buyer_name__icontains=f_buyer)
    if f_style:
        qs = qs.filter(style_no__icontains=f_style)
    if f_gauge:
        qs = qs.filter(gauge__icontains=f_gauge)
    if f_po:
        qs = qs.filter(po_numbers__icontains=f_po)
    if f_color:
        qs = qs.filter(colors__color_name__icontains=f_color).distinct()
    if f_sys_id:
        qs = qs.filter(system_id__icontains=f_sys_id)
    if f_user:
        qs = qs.filter(
            Q(created_by__username__icontains=f_user) |
            Q(created_by__first_name__icontains=f_user) |
            Q(created_by__last_name__icontains=f_user)
        )

    def format_order_row(idx, o):
        if o.created_at:
            local_dt = timezone.localtime(o.created_at) if timezone.is_aware(o.created_at) else o.created_at
            entry_date_str = local_dt.strftime('%d-%b-%Y %I:%M %p')
        else:
            entry_date_str = ''

        user_str = (o.created_by.get_full_name().strip() or o.created_by.username) if o.created_by else '-'
        color_str = ", ".join([c.color_name for c in o.colors.all()])
        return {
            'sl': idx,
            'job_no': o.job_no or '',
            'buyer': o.buyer.buyer_name if o.buyer else '',
            'style': o.style_no or '',
            'gauge': o.gauge or '',
            'po': o.po_numbers or '',
            'color': color_str,
            'order_qty': o.total_order_qty or 0,
            'entry_date': entry_date_str,
            'system_id': o.system_id or '',
            'entry_user': user_str,
        }

    if not f_qty and not f_date and not f_sl:
        total_count = qs.count()
        total_pages = max(1, (total_count + per_page - 1) // per_page)
        if page > total_pages:
            page = total_pages
        start_idx = (page - 1) * per_page
        end_idx = start_idx + per_page
        page_orders = list(qs[start_idx:end_idx])
        rows = [format_order_row(idx, o) for idx, o in enumerate(page_orders, start=start_idx + 1)]
    else:
        filtered_rows = []
        for idx, o in enumerate(qs, start=1):
            row = format_order_row(idx, o)
            qty_str = str(row['order_qty'])
            qty_comma_str = f"{row['order_qty']:,}"

            if f_sl and f_sl not in str(idx):
                continue
            if f_qty and (f_qty not in qty_str.lower() and f_qty not in qty_comma_str.lower()):
                continue
            if f_date and f_date not in row['entry_date'].lower():
                continue
            filtered_rows.append(row)

        total_count = len(filtered_rows)
        total_pages = max(1, (total_count + per_page - 1) // per_page)
        if page > total_pages:
            page = total_pages
        start_idx = (page - 1) * per_page
        end_idx = start_idx + per_page
        rows = filtered_rows[start_idx:end_idx]

    return JsonResponse({
        'status': 'success',
        'orders': rows,
        'page': page,
        'per_page': per_page,
        'total_count': total_count,
        'total_pages': total_pages,
        'has_next': page < total_pages,
        'has_prev': page > 1,
    })