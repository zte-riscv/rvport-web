import { Injectable } from '@angular/core';
import { Router } from '@angular/router'
import { AuthApi } from '../api/auth-api.service';
import { Subject } from 'rxjs';
import { SourceCodeMigComponent } from '../source-codemig/source-codemig.component';
import { CodemigTaskViewComponent } from '../codemig-task-view/codemig-task-view.component';
@Injectable({
  providedIn: 'root'
})
export class LogoutService {
  private _logout$ = new Subject<void>();
  public logout$ = this._logout$.asObservable();

  constructor(
    private router: Router,
    private authApi: AuthApi
  ) { }

  logout(){
    this.authApi.logout().subscribe();;
    // 停掉残留的 static 轮询（组件销毁时故意不退订以保通知可达，
    // 登出时统一收口——避免轮询闭包用残留 session 继续打接口）
    SourceCodeMigComponent.stopAllStaticPolling();
    CodemigTaskViewComponent.stopAllStaticPolling();
    // 清除本地缓存信息
    localStorage.clear();
    this._logout$.next();
    // 跳转登录页
    this.router.navigateByUrl('/login');
  }
}
